// SPDX-License-Identifier: GPL-2.0-or-later
//
// Google Apps Script for the LinDVB feedback mailbox: turns the RadioDNS
// server mails that LinDVB prepares (Preferences > EPG > Share with the
// community) into GitHub issues. The workflow .github/workflows/radiodns-servers.yml
// then checks the servers, adds the working ones to lindvb/radiodns-servers.json
// and closes the issue. Nothing of the sender (address, name, other text) is
// published: the issue only holds the host names found in the mail.
//
// Setup, once, signed in as the feedback mailbox at https://script.google.com:
//   1. New project, paste this file.
//   2. Project settings > Script properties: GITHUB_TOKEN = a fine-grained
//      token for the repository thommy87/LinDVB with only "Issues: read and
//      write" (https://github.com/settings/personal-access-tokens/new).
//   3. Run intake() once and allow access to Gmail and external requests.
//   4. Triggers > Add trigger: intake, time-driven, every 15 minutes.
//
// Handled mails get the Gmail label "lindvb-radiodns" and are marked read.

const REPO = "thommy87/LinDVB";
const SUBJECT = "RadioDNS server";           // LinDVB's subject starts so
const LABEL = "lindvb-radiodns";
const MAX_HOSTS = 20;

function intake() {
  const token = PropertiesService.getScriptProperties().getProperty("GITHUB_TOKEN");
  if (!token) throw new Error("Script property GITHUB_TOKEN is missing");
  const label = GmailApp.getUserLabelByName(LABEL) || GmailApp.createLabel(LABEL);
  const threads = GmailApp.search(`subject:"${SUBJECT}" -label:${LABEL} newer_than:30d`, 0, 20);
  for (const thread of threads) {
    for (const msg of thread.getMessages()) {
      if (!msg.getSubject().startsWith(SUBJECT)) continue;
      const hosts = hostsOf(msg.getPlainBody());
      if (hosts.length) openIssue(token, hosts);
    }
    thread.addLabel(label);
    thread.markRead();
  }
}

// The host names under "### Servers" (else in the whole mail): "host",
// "host:port" or an address "https://host/...", lowercase, no IP addresses.
function hostsOf(text) {
  const section = /^###\s*Servers\s*$([\s\S]*?)(?:^###\s|^\(LinDVB|$(?![\s\S]))/m.exec(text || "");
  const part = section ? section[1] : (text || "");
  const out = [];
  for (let token of part.split(/[\s,;<>()\[\]"'`|]+/)) {
    token = token.trim().toLowerCase().replace(/\.$/, "");
    const url = /^https?:\/\/([^\/:?#]+)(?::(\d+))?/.exec(token);
    if (url) token = url[1] + ":" + (url[2] || (token.startsWith("https") ? "443" : "80"));
    if (/^(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z][a-z0-9-]{0,62}(?::\d{1,5})?$/.test(token)
        && out.indexOf(token) < 0) out.push(token);
  }
  return out.slice(0, MAX_HOSTS);
}

function openIssue(token, hosts) {
  const title = `${SUBJECT}: ${hosts[0]}` + (hosts.length > 1 ? ` (+${hosts.length - 1})` : "");
  const body = "### Servers\n\n" + hosts.join("\n") + "\n\n(sent by e-mail from LinDVB)\n";
  const res = UrlFetchApp.fetch(`https://api.github.com/repos/${REPO}/issues`, {
    method: "post",
    contentType: "application/json",
    headers: {Authorization: `Bearer ${token}`, Accept: "application/vnd.github+json"},
    payload: JSON.stringify({title: title, body: body}),
    muteHttpExceptions: true,
  });
  if (res.getResponseCode() >= 300) {
    throw new Error(`GitHub answered ${res.getResponseCode()}: ${res.getContentText()}`);
  }
}
