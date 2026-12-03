// PUT a file to a presigned URL with upload progress (fetch cannot report it). Sends exactly the ticket's headers.
import type { UploadTicket } from "./projects";

export function putFile(ticket: UploadTicket, file: Blob, onProgress?: (pct: number) => void, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("PUT", ticket.upload_url);
    for (const [k, v] of Object.entries(ticket.headers)) x.setRequestHeader(k, v);
    x.upload.onprogress = (e) => { if (e.lengthComputable) onProgress?.(Math.round((100 * e.loaded) / e.total)); };
    x.onload = () => (x.status >= 200 && x.status < 300 ? (onProgress?.(100), resolve()) : reject(new Error(`HTTP ${x.status}`)));
    x.onerror = () => reject(new Error("network"));
    x.onabort = () => reject(new Error("aborted"));
    signal?.addEventListener("abort", () => x.abort());
    x.send(file);
  });
}
