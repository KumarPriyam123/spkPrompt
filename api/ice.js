"use strict";

function roomName(url) {
  return typeof url === "string" ? url.trim().replace(/\/+$/, "").toLowerCase() : "";
}

async function cloudflareServers(key, token) {
  const response = await fetch(
    "https://rtc.live.cloudflare.com/v1/turn/keys/" + encodeURIComponent(key) + "/credentials/generate-ice-servers", {
      method: "POST",
      headers: {Authorization: "Bearer " + token, "Content-Type": "application/json"},
      body: JSON.stringify({ttl: 43200}),
      signal: AbortSignal.timeout(4000)
    });
  if (!response.ok) throw Error("TURN request failed.");
  const {iceServers} = await response.json();
  const servers = [];
  for (const {urls, username, credential} of iceServers) {
    const turn = [urls].flat().filter(url => /^turns?:/i.test(url));
    if (!turn.length || !username || !credential) continue;
    const preferred = [
      turn.find(url => /^turn:.*:3478\?transport=udp$/i.test(url)),
      turn.find(url => /^turns:.*:443\?transport=tcp$/i.test(url))
    ].filter(Boolean);
    servers.push({urls: preferred.length ? preferred : turn, username, credential});
  }
  if (!servers.length) throw Error("No TURN servers returned.");
  return servers;
}

module.exports = async (req, res) => {
  res.setHeader("Cache-Control", "no-store");
  if (req.method !== "POST") return res.status(405).json({error: "Use POST."});

  const {TURN_KEY_ID, TURN_KEY_API_TOKEN, TURN_URLS, TURN_USERNAME, TURN_PASSWORD, FIREBASE_URL} = process.env;
  const cloudflare = TURN_KEY_ID && TURN_KEY_API_TOKEN;
  const urls = (TURN_URLS || "").split(",").map(url => url.trim()).filter(Boolean);
  if (!cloudflare && !(urls.length && TURN_USERNAME && TURN_PASSWORD)) {
    return res.status(200).json({iceServers: []});
  }
  const owner = roomName(FIREBASE_URL);
  if (!owner) return res.status(503).json({error: "Set FIREBASE_URL to enable the relay."});
  if (roomName(req.body?.room) !== owner) return res.status(403).json({error: "Unknown room."});

  try {
    const iceServers = cloudflare
      ? await cloudflareServers(TURN_KEY_ID, TURN_KEY_API_TOKEN)
      : [{urls, username: TURN_USERNAME, credential: TURN_PASSWORD}];
    return res.status(200).json({iceServers});
  } catch {
    return res.status(502).json({error: "Could not get relay credentials."});
  }
};
