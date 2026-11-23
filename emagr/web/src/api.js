// Same-origin JSON client. Browser mutations require the double-submit CSRF token.
const csrf = () => document.cookie.split('; ')
  .map(part => part.split('='))
  .find(pair => pair[0] === 'emagr_csrf')?.[1] || '';

export async function api(path, body) {
  const options = { method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin' };
  if (body !== undefined) {
    options.headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf() };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data;
  try { data = await response.json(); }
  catch { throw new Error(`Invalid service response (${response.status})`); }
  if (!response.ok) {
    const error = new Error(data.error || `HTTP ${response.status}`);
    error.code = data.code;
    error.status = response.status;
    throw error;
  }
  return data;
}

export const fileDataUrl = file => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(reader.result);
  reader.onerror = reject;
  reader.readAsDataURL(file);
});
