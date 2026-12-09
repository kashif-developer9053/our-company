// Instagram, by hand. Instagram has no link that pre-types a message (unlike
// WhatsApp), so the app copies the message and opens the chat; the CEO pastes
// it and presses send. Nothing here talks to Instagram's servers.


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

/** Copy the message, then open their Instagram page in one reused tab.
 *  The profile page, not the ig.me chat link: it opens the same way in every
 *  browser and on every account, and "Message" is one click from there.
 *  Without a saved page, a search for it opens instead.
 *  Returns a short line to show the user. */
export function copyAndOpenInstagram(handle: string, text: string,
                                     business = "", city = ""): string {
  let copied = copyNow(text);
  if (!copied && navigator.clipboard) {
    navigator.clipboard.writeText(text).catch(() => { /* reported below */ });
    copied = true;
  }
  const url = handle ? instagramProfileUrl(handle) : instagramSearchUrl(business, city);
  const win = window.open(url, handle ? "eldiancore_instagram" : "_blank");
  if (!win) return "⚠ Your browser blocked the Instagram tab — allow popups for this site.";
  win.focus();
  if (!copied) return "⚠ Instagram opened, but copy failed — select the message and copy it yourself.";
  return handle
    ? `✓ Message copied. @${handle} opened — press "Message", paste (Ctrl+V) and send.`
    : "✓ Message copied. We have no Instagram page saved for them, so a search opened — " +
      "open their page, press \"Message\", paste (Ctrl+V) and send.";
}
