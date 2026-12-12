/**
 * Fore-Sense Gmail relay: lets the server send OTP / alert emails from your Gmail over HTTPS.
 * Needed because Render's free plan (and many campus networks) block SMTP ports.
 *
 * Setup (signed in as the sending Gmail account, e.g. your-address@gmail.com):
 *  1. https://script.google.com  ->  New project  ->  replace everything with this file.
 *  2. Put your own long random value in SECRET (the same value goes in GMAIL_RELAY_SECRET).
 *  3. Deploy -> New deployment -> type "Web app"
 *       Execute as: Me      Who has access: Anyone
 *     Authorise when asked (Advanced -> Go to project -> Allow). Copy the Web app URL.
 *  4. Set GMAIL_RELAY_URL (the URL) and GMAIL_RELAY_SECRET in .env and in Render -> Environment.
 * Limit: about 100 emails per day on a free Gmail account.
 */
const SECRET = 'PASTE_YOUR_SECRET_HERE';

function doPost(e) {
  let out;
  try {
    const d = JSON.parse(e.postData.contents);
    if (d.secret !== SECRET) {
      out = { ok: false, error: 'forbidden' };
    } else if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(d.to || '')) {
      out = { ok: false, error: 'bad recipient' };
    } else {
      MailApp.sendEmail({ to: d.to, subject: String(d.subject).slice(0, 200), body: d.text || '',
                          htmlBody: d.html || '', name: d.name || 'Fore-Sense' });
      out = { ok: true, remaining_today: MailApp.getRemainingDailyQuota() };
    }
  } catch (err) {
    out = { ok: false, error: String(err) };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}
