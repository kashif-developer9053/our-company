// Instagram, by hand. Instagram has no link that pre-types a message (unlike
// WhatsApp), so the app copies the message and opens the chat; the CEO pastes
// it and presses send. Nothing here talks to Instagram's servers.

// ig.me/m/<username> opens a direct-message chat with that account.
export const instagramChatUrl = (handle: string) =>
  `https://ig.me/m/${encodeURIComponent(handle)}`;

export const instagramProfileUrl = (handle: string) =>
  `https://www.instagram.com/${encodeURIComponent(handle)}/`;

// No saved page: a web search limited to Instagram for this business.
export const instagramSearchUrl = (business: string, city = "") =>
  `https://www.google.com/search?q=${encodeURIComponent(
    `site:instagram.com "${business}" ${city}`.trim())}`;

// Copy synchronously first: once the new tab takes focus, the async clipboard
// API refuses to write ("document is not focused").
function copyNow(text: string): boolean {
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

/** Copy the message, then open their Instagram chat in one reused tab.
 *  Returns a short line to show the user. */
export function copyAndOpenInstagram(handle: string, text: string): string {
  let copied = copyNow(text);
  if (!copied && navigator.clipboard) {
    navigator.clipboard.writeText(text).catch(() => { /* reported below */ });
    copied = true;
  }
  const win = window.open(instagramChatUrl(handle), "eldiancore_instagram");
  if (!win) return "⚠ Your browser blocked the Instagram tab — allow popups for this site.";
  win.focus();
  return copied
    ? `✓ Message copied. Instagram opened for @${handle} — paste it (Ctrl+V) and press send.`
    : "⚠ Instagram opened, but copy failed — select the message and copy it yourself.";
}
