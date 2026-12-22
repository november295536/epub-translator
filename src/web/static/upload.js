// Uploading a book: used by the shelf's drop zone and by /new.

// The file types the server takes (POST /api/upload)
const BOOK_TYPES = ['.epub'];
const MAX_BOOK_SIZE = 50 * 1024 * 1024;

// Uploads `file`; resolves to {path, filename, size}, throws an Error whose
// message is for the user.
async function uploadBook(file) {
    if (!BOOK_TYPES.some(type => file.name.toLowerCase().endsWith(type))) {
        throw new Error('請選擇 EPUB 檔案');
    }
    if (file.size > MAX_BOOK_SIZE) throw new Error('檔案過大，上限為 50 MB');
    const form = new FormData();
    form.append('file', file);
    const res = await fetch('/api/upload', { method: 'POST', body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || '上傳失敗');
    return { path: data.path, filename: data.filename, size: file.size };
}
