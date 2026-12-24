// Uploading a book: used by the shelf's drop zone and by /new.

// The file types the server takes (POST /api/upload) and their size limits
// in MB (a scanned PDF is large)
const BOOK_TYPES = { '.epub': 50, '.pdf': 1000 };

// Uploads `file`; resolves to {kind, path, filename, size}, throws an Error
// whose message is for the user.
async function uploadBook(file) {
    const type = Object.keys(BOOK_TYPES).find(t => file.name.toLowerCase().endsWith(t));
    if (!type) throw new Error('請選擇 EPUB 或 PDF 檔案');
    if (file.size > BOOK_TYPES[type] * 1024 * 1024) {
        throw new Error(`檔案過大，${type.slice(1).toUpperCase()} 上限為 ${BOOK_TYPES[type]} MB`);
    }
    const form = new FormData();
    form.append('file', file);
    const res = await fetch('/api/upload', { method: 'POST', body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || '上傳失敗');
    return { kind: data.kind, path: data.path, filename: data.filename, size: file.size };
}
