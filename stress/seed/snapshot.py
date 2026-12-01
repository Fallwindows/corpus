"""Volume snapshot / restore of seeded shard data volumes.

snapshot : stop the shard containers (clean shutdown => consistent PGDATA), copy each data volume
           into a NEW labelled volume (`cpx-seed-shard-N`, `cpx-seed-identity`), restart. Done ONCE.
           Costs one full copy of the data in SSD writes. Refuses if the target volume exists.
restore  : bring the working volumes back to the golden state. Two modes:
           delta (default) - page-level in-place sync (perl in the postgres:16 image): reads both
                 volumes fully (reads are free in the SSD budget) and WRITES ONLY PAGES THAT DIFFER,
                 so cost ~= what the experiment dirtied (typically a few GB incl. WAL), not 80 GB.
           copy  - wipe + `cp -a` (full rewrite; fallback).
           Docker has no volume rename/clone and the Docker VM filesystem has no reflinks, so a
           "swap" is impossible without recreating containers on different volume names, and running
           the experiment directly on the golden volume would destroy it. Delta restore is the
           cheapest correct option. `restore --check` is a read-only compare (0 diffs expected).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass

from stress.chaos import dockerutil as dk

IMAGE = "postgres:16"
SEED_LABEL = "com.corpusplat.seed"

DELTA_PERL = r'''
use strict; use warnings;
my ($SRC,$DST)=("/src","/dst"); my $DRY=$ENV{DRY}?1:0; my $PAGE=8192; my $CH=8*1024*1024;
my %st=(files=>0,new=>0,removed=>0,diff_pages=>0,bytes_written=>0,bytes_read=>0);
sub rmtree_all { my $p=shift; if(-d $p && !-l $p){ opendir(my $d,$p); my @e=grep{$_ ne "." && $_ ne ".."} readdir($d); closedir($d);
  rmtree_all("$p/$_") for @e; $DRY or rmdir($p); } else { $DRY or unlink($p); } $st{removed}++; }
sub walk { my ($rel)=@_; my $s="$SRC$rel"; my $d="$DST$rel";
  opendir(my $dh,$s) or die "opendir $s: $!"; my @ents=grep{$_ ne "." && $_ ne ".."} readdir($dh); closedir($dh);
  my %have=map{$_=>1}@ents;
  if(-d $d){ opendir(my $dd,$d); for my $e (grep{$_ ne "." && $_ ne ".."} readdir($dd)){ rmtree_all("$d/$e") unless $have{$e}; } closedir($dd); }
  for my $e (@ents){ my $sp="$s/$e"; my $dp="$d/$e"; my @ss=lstat($sp);
    if(-l $sp){ my $t=readlink($sp); if(!-l $dp || readlink($dp) ne $t){ unless($DRY){ unlink($dp); symlink($t,$dp);} $st{new}++; } next; }
    if(-d $sp){ unless(-d $dp){ $DRY or do{ mkdir($dp); chown($ss[4],$ss[5],$dp); chmod($ss[2]&07777,$dp);}; $st{new}++; }
      walk("$rel/$e") if -d $dp || $DRY; next; }
    $st{files}++;
    my $new=!-f $dp; if($new){ $st{new}++; unless($DRY){ open(my $o,">",$dp) or die; close($o); chown($ss[4],$ss[5],$dp); chmod($ss[2]&07777,$dp);} }
    my $size=$ss[7]; open(my $in,"<:raw",$sp) or die "open $sp: $!";
    my $out; my $dsz = $new?0:(-s $dp); unless($DRY){ open($out,"+<:raw",$dp) or die "open $dp: $!"; }
    elsif(!$new){ open($out,"<:raw",$dp) or die; }
    my $off=0;
    while($off<$size){ my $n=$size-$off<$CH?$size-$off:$CH; my ($a,$b)=("",""); sysread($in,$a,$n)==$n or die "short read $sp";
      $st{bytes_read}+=$n;
      my $have=0; if($off<$dsz){ $have=$dsz-$off<$n?$dsz-$off:$n; sysseek($out,$off,0); sysread($out,$b,$have); $st{bytes_read}+=$have; }
      if($have!=$n || $a ne $b){
        for(my $o=0;$o<$n;$o+=$PAGE){ my $l=$n-$o<$PAGE?$n-$o:$PAGE; my $pa=substr($a,$o,$l);
          my $pb=($o<$have)?substr($b,$o,($have-$o<$l?$have-$o:$l)):""; if($pa ne $pb){ $st{diff_pages}++; $st{bytes_written}+=$l;
            unless($DRY){ sysseek($out,$off+$o,0); syswrite($out,$pa)==$l or die "write"; } } } }
      $off+=$n; }
    if(!$DRY && defined $out && $dsz>$size){ truncate($out,$size); $st{diff_pages}++; }
    close($in); close($out) if defined $out; } }
walk("");
print join(" ",map{"$_=$st{$_}"}sort keys %st),"\n";
'''


@dataclass
class VolPair:
    container: str
    volume: str      # working data volume (resolved from the container mount)
    golden: str


def resolve(containers: list[str], prefix: str) -> list[VolPair]:
    pairs = []
    for i, cn in enumerate(containers):
        c = dk.inspect(cn)
        tag = cn[len("cpx-"):]
        golden = f"{prefix}{tag}" if prefix.endswith("-") else f"{prefix}-{tag}"
        pairs.append(VolPair(cn, dk.data_volume(c), golden))
    return pairs


def _run_helper(name: str, mounts: list[str], script: str, env: dict | None = None, timeout: float = 24 * 3600) -> str:
    args = ["run", "--rm", "--name", name, "--label", "com.corpusplat=1", "--entrypoint", "sh"]
    for e, v in (env or {}).items():
        args += ["-e", f"{e}={v}"]
    for m in mounts:
        args += ["-v", m]
    args += [IMAGE, "-c", script]
    return dk.docker(*args, timeout=timeout).stdout.strip()


def snapshot(containers: list[str], prefix: str = "cpx-seed-", *, restart: bool = True,
             log=print) -> list[VolPair]:
    """Copy each container's data volume to a new labelled golden volume. Refuses to overwrite."""
    pairs = resolve(containers, prefix)
    for p in pairs:
        if dk.docker("volume", "inspect", p.golden, check=False).returncode == 0:
            raise SystemExit(f"golden volume {p.golden} already exists - snapshot is ONCE (delete it "
                             f"deliberately with `docker volume rm {p.golden}` if you really want a new one)")
    was_running = {p.container: dk.inspect(p.container).running for p in pairs}
    for p in pairs:
        if was_running[p.container]:
            log(f"stopping {p.container} (clean shutdown)")
            dk.stop(p.container, timeout=120)
    try:
        for p in pairs:
            t0 = time.monotonic()
            dk.docker("volume", "create", "--label", "com.corpusplat=1", "--label", f"{SEED_LABEL}=1",
                      "--label", f"{SEED_LABEL}.source={p.container}",
                      "--label", f"{SEED_LABEL}.taken_at={time.strftime('%Y-%m-%dT%H:%M:%S%z')}", p.golden)
            _run_helper(f"cpx-seedcopy-{p.container[4:]}", [f"{p.volume}:/src:ro", f"{p.golden}:/dst"],
                        "cp -a /src/. /dst/ && sync")
            log(f"snapshot {p.volume} -> {p.golden} in {time.monotonic() - t0:.0f}s")
    finally:
        if restart:
            for p in pairs:
                if was_running[p.container]:
                    dk.start(p.container)
            for p in pairs:
                if was_running[p.container]:
                    dk.wait_healthy(p.container)
    return pairs


def restore(containers: list[str], prefix: str = "cpx-seed-", *, mode: str = "delta",
            check_only: bool = False, start: bool = True, log=print) -> dict:
    pairs = resolve(containers, prefix)
    for p in pairs:
        d = dk.volume_ours(p.golden)
        if (d.get("Labels") or {}).get(SEED_LABEL) != "1":
            raise dk.Refused(f"{p.golden} is not a seed snapshot volume")
    was_running = {p.container: dk.inspect(p.container).running for p in pairs}
    for p in pairs:
        if was_running[p.container]:
            dk.stop(p.container, timeout=60)
    out = {}
    try:
        for p in pairs:
            t0 = time.monotonic()
            mounts = [f"{p.golden}:/src:ro", f"{p.volume}:/dst"]
            nm = f"cpx-seedrestore-{p.container[4:]}"
            if mode == "delta" or check_only:
                res = _run_helper(nm, mounts, "cat > /tmp/delta.pl <<'PERL'\n" + DELTA_PERL + "\nPERL\nperl /tmp/delta.pl",
                                  env={"DRY": "1"} if check_only else None)
                stats = dict(kv.split("=") for kv in res.split()[-6:] if "=" in kv)
                out[p.container] = {k: int(v) for k, v in stats.items()}
            elif mode == "copy":
                _run_helper(nm, mounts, "find /dst -mindepth 1 -delete && cp -a /src/. /dst/ && sync")
                out[p.container] = {"mode": "copy"}
            else:
                raise ValueError(mode)
            out[p.container]["seconds"] = round(time.monotonic() - t0, 1)
            log(f"{'check' if check_only else 'restore'} {p.golden} -> {p.volume}: {out[p.container]}")
    finally:
        if start:
            for p in pairs:
                if was_running[p.container]:
                    dk.start(p.container)
            for p in pairs:
                if was_running[p.container]:
                    dk.wait_healthy(p.container)
    return out


def info(prefix: str = "cpx-seed-") -> list[dict]:
    r = dk.docker("volume", "ls", "--filter", f"label={SEED_LABEL}=1", "--format", "{{json .}}")
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
