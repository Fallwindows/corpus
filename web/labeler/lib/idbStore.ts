import type { OutboxEntry, OutboxStore } from "./outbox";

const DB_NAME = "corpus-labeler";
const STORE = "outbox";
const VERSION = 1;

function req<T>(r: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

/** IndexedDB-backed outbox store. Entries survive reloads, tab closes and going offline. */
export class IdbStore implements OutboxStore {
  private dbp: Promise<IDBDatabase> | null = null;

  constructor(private factory: IDBFactory = globalThis.indexedDB, private name = DB_NAME) {}

  private db(): Promise<IDBDatabase> {
    if (!this.dbp) {
      this.dbp = new Promise((resolve, reject) => {
        const open = this.factory.open(this.name, VERSION);
        open.onupgradeneeded = () => {
          const db = open.result;
          if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: "key" });
        };
        open.onsuccess = () => resolve(open.result);
        open.onerror = () => reject(open.error);
      });
    }
    return this.dbp;
  }

  private async tx<T>(mode: IDBTransactionMode, fn: (s: IDBObjectStore) => IDBRequest<T>): Promise<T> {
    const db = await this.db();
    const t = db.transaction(STORE, mode);
    const done = new Promise<void>((resolve, reject) => {
      t.oncomplete = () => resolve();
      t.onerror = () => reject(t.error);
      t.onabort = () => reject(t.error);
    });
    const [result] = await Promise.all([req(fn(t.objectStore(STORE))), done]);
    return result;
  }

  async put(e: OutboxEntry) { await this.tx("readwrite", (s) => s.put(e)); }
  async delete(key: string) { await this.tx("readwrite", (s) => s.delete(key)); }
  async get(key: string) { return (await this.tx("readonly", (s) => s.get(key))) as OutboxEntry | undefined; }
  async all() { return (await this.tx("readonly", (s) => s.getAll())) as OutboxEntry[]; }
}
