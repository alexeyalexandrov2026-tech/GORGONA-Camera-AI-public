const pages = {
  '/': {
    title: 'GORGONA Camera Archive',
    content: `<h1>GORGONA Camera Archive</h1>
      <p>GORGONA is a locally operated camera monitor. The optional archive sends completed
      event evidence from the owner's computer directly to a folder in the owner's Google Drive.
      Camera capture, analysis and alerts run on the local computer.</p>
      <p>GORGONA использует Google Диск владельца для архива событий. Захват видео, анализ и
      оповещения выполняются на локальном компьютере.</p>
      <p>This site provides information about the Google Drive connection. It does not display
      camera footage or accept uploads.</p>`,
  },
  '/privacy': {
    title: 'Privacy policy — GORGONA Camera Archive',
    content: `<h1>Privacy policy</h1><p>Effective September 27, 2026.</p>
      <h2>Data accessed</h2><p>When the owner enables the archive, GORGONA uses the Google Drive
      <code>drive.file</code> permission to create, verify and read back only files associated
      with this application. It does not request access to the rest of the owner's Drive.</p>
      <h2>Use and storage</h2><p>Completed event images, video clips and event descriptions are
      uploaded to the owner's Google Drive account when archiving is enabled. The archive
      uploader verifies size and checksum. Local storage limits and retention rules also
      apply. A bounded local buffer may hold evidence while
      a recording finishes or the network or Drive is unavailable. A local event database and
      operational logs remain on the owner's computer for monitoring and recovery. The optional
      event feed carries metadata separately. Consented corrections can include a selected
      crop and a note. Neither service requires continuous uploading of camera video.</p>
      <h2>Sharing and retention</h2><p>GORGONA does not use Drive data for advertising and does
      not share the archive with other users. Google processes files as the Drive provider under
      the owner's Google account. Archive files stay in that account until the owner removes
      them. Disconnecting the app stops future access; it does not automatically erase files
      already stored in Drive.</p>
      <h2>Security and control</h2><p>OAuth credentials are stored locally outside the source
      repository. The owner may revoke Drive access in Google Account settings and delete the
      archive folder in Google Drive. For questions, contact the operator of your installation.</p>
      <h2>Кратко по-русски</h2><p>Архив передаёт снимки, ролики и описания событий в Google Диск
      владельца, если он включил эту функцию. На ПК действуют лимиты буфера и правила хранения.
      Отдельно можно включить ленту метаданных. При согласии владельца исправление может
      содержать фрагмент изображения и заметку.
      Приложение не запрашивает доступ ко всему Диску, не использует данные для рекламы и не
      открывает архив другим пользователям. Доступ можно отозвать в настройках Google.</p>`,
  },
  '/terms': {
    title: 'Terms — GORGONA Camera Archive',
    content: `<h1>Terms of use</h1><p>GORGONA Camera Archive is an optional feature of a locally
      operated camera monitor. The owner controls the cameras, Google account, evidence, and
      storage quota. Google Drive availability and account limits govern remote storage.
      The owner can disable the connection and remove archived files at any time.</p>
      <p>Архив — дополнительная функция локальной системы GORGONA. Владелец управляет
      камерами, аккаунтом Google и сохранёнными файлами.</p>`,
  },
};

// The one inline block on the page. The policy allows exactly this text, by its hash, and
// nothing else: no scripts, frames, forms or third-party resources.
export const STYLE = `
    :root{color-scheme:light;font:16px/1.6 system-ui,sans-serif;color:#172133;background:#f7f9fc}
    body{margin:0}main{max-width:760px;margin:0 auto;padding:48px 24px 80px}
    header,footer{max-width:760px;margin:auto;padding:20px 24px;border-bottom:1px solid #d8e0eb}
    footer{border-top:1px solid #d8e0eb;border-bottom:0}h1{line-height:1.2;font-size:2.2rem}
    h2{margin-top:2rem;font-size:1.25rem}a{color:#1556ad}nav{display:flex;gap:18px;flex-wrap:wrap}
    code{background:#e9eef5;padding:2px 4px;border-radius:3px}
    `;
let styleHash;

export async function contentSecurityPolicy() {
  if (!styleHash) {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(STYLE));
    styleHash = btoa(String.fromCharCode(...new Uint8Array(digest)));
  }
  return `default-src 'none'; style-src 'sha256-${styleHash}'; base-uri 'none'; ` +
    "form-action 'none'; frame-ancestors 'none'";
}

function render(page) {
  return `<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>${page.title}</title><style>${STYLE}</style></head><body><header><strong>GORGONA Camera Archive</strong></header>
    <main>${page.content}</main><footer><nav>
    <a href="/">Home</a><a href="/privacy">Privacy policy</a>
    <a href="/terms">Terms</a></nav></footer></body></html>`;
}

export default {
  async fetch(request) {
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response('Method not allowed', { status: 405, headers: { Allow: 'GET, HEAD' } });
    }
    const path = new URL(request.url).pathname.replace(/\/$/, '') || '/';
    const page = pages[path];
    if (!page) return new Response('Not found', { status: 404 });
    return new Response(request.method === 'HEAD' ? null : render(page), {
      headers: { 'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'public, max-age=300', 'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
        'Content-Security-Policy': await contentSecurityPolicy() },
    });
  },
};
