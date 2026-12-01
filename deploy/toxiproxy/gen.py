"""Regenerates proxies.json: toxiproxy listen 16640+N -> host.docker.internal:16540+N."""
import json

rows = [{"name": f"shard-{i}", "listen": f"0.0.0.0:{16640 + i}",
         "upstream": f"host.docker.internal:{16540 + i}", "enabled": True} for i in range(8)]
with open("proxies.json", "w") as f:
    json.dump(rows, f, indent=2)
    f.write("\n")
