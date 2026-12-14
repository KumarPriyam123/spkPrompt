import assert from "node:assert/strict";
import test from "node:test";
import ice from "../api/ice.js";

const room = "https://example.firebaseio.com";
const cloudflare = {FIREBASE_URL: room, TURN_KEY_ID: "key", TURN_KEY_API_TOKEN: "private-token"};
const fixed = {
  FIREBASE_URL: room, TURN_URLS: "turn:one, turns:two, ", TURN_USERNAME: "user", TURN_PASSWORD: "password"
};

async function request(t, env, body = {room}, method = "POST", upstream) {
  const original = process.env;
  process.env = {...env};
  t.after(() => { process.env = original; });
  const fetch = t.mock.method(globalThis, "fetch", upstream || (() => {
    throw Error("Unexpected request");
  }));
  const headers = new Headers();
  const res = {
    setHeader(name, value) { headers.set(name, value); },
    status(code) { this.code = code; return this; },
    json(value) { this.body = value; }
  };
  await ice({method, body}, res);
  assert.equal(headers.get("Cache-Control"), "no-store");
  assert.equal([...headers.keys()].some(key => key.startsWith("access-control-")), false);
  assert.equal(fetch.mock.callCount(), upstream ? 1 : 0);
  return {code: res.code, body: res.body};
}

test("no relay configured", async t => {
  assert.deepEqual(await request(t, {}), {code: 200, body: {iceServers: []}});
});

test("static credentials for the owner's room", async t => {
  const result = await request(t, {...fixed, FIREBASE_URL: " " + room + "/"}, {room: room.toUpperCase() + "/// "});
  assert.deepEqual(result, {code: 200, body: {iceServers: [
    {urls: ["turn:one", "turns:two"], username: "user", credential: "password"}
  ]}});
});

test("wrong room cannot request Cloudflare credentials", async t => {
  const result = await request(t, cloudflare, {room: room + ".other"});
  assert.equal(result.code, 403);
  assert.ok(!result.body.iceServers);
});

test("missing room cannot get static credentials", async t => {
  const result = await request(t, fixed, {});
  assert.equal(result.code, 403);
  assert.ok(!result.body.iceServers);
});

test("a configured relay needs FIREBASE_URL", async t => {
  const result = await request(t, {...cloudflare, FIREBASE_URL: ""});
  assert.equal(result.code, 503);
  assert.match(result.body.error, /set FIREBASE_URL/i);
  assert.ok(!result.body.iceServers);
});

test("Cloudflare takes precedence and returns only UDP 3478 then TLS 443", async t => {
  const udp = "turn:turn.example.com:3478?transport=udp";
  const tls = "turns:turn.example.com:443?transport=tcp";
  const result = await request(t, {...fixed, ...cloudflare}, {room}, "POST", async (url, options) => {
    assert.equal(url, "https://rtc.live.cloudflare.com/v1/turn/keys/key/credentials/generate-ice-servers");
    assert.equal(options.method, "POST");
    assert.equal(new Headers(options.headers).get("Authorization"), "Bearer " + cloudflare.TURN_KEY_API_TOKEN);
    assert.deepEqual(JSON.parse(options.body), {ttl: 43200});
    assert.ok(options.signal instanceof AbortSignal);
    return Response.json({iceServers: [
      {urls: ["stun:stun.example.com:3478"]},
      {urls: [tls, "turn:turn.example.com:3478?transport=tcp", "turn:turn.example.com:53?transport=udp",
        "turn:turn.example.com:80?transport=tcp", udp, "turns:turn.example.com:5349?transport=tcp"],
        username: "temporary", credential: "secret"}
    ]}, {status: 201});
  });
  assert.deepEqual(result, {code: 200, body: {iceServers: [
    {urls: [udp, tls], username: "temporary", credential: "secret"}
  ]}});
});

test("keeps all TURN URLs when neither preferred URL is present", async t => {
  const urls = ["turn:relay:80?transport=tcp", "turns:relay:5349?transport=tcp"];
  const server = {urls, username: "temporary", credential: "secret"};
  const result = await request(t, cloudflare, {room}, "POST", async () =>
    Response.json({iceServers: [{urls: ["stun:example"]}, server]}, {status: 201}));
  assert.deepEqual(result, {code: 200, body: {iceServers: [server]}});
});

test("upstream failures reveal neither token nor response body", async t => {
  const result = await request(t, cloudflare, {room}, "POST", async () =>
    new Response("private-body " + cloudflare.TURN_KEY_API_TOKEN, {status: 401}));
  assert.equal(result.code, 502);
  assert.ok(result.body.error);
  assert.doesNotMatch(JSON.stringify(result.body), /private-body|private-token/);
});

test("upstream timeout gives a short error", async t => {
  const result = await request(t, cloudflare, {room}, "POST", async () => {
    throw new DOMException(cloudflare.TURN_KEY_API_TOKEN, "TimeoutError");
  });
  assert.equal(result.code, 502);
  assert.ok(result.body.error);
  assert.doesNotMatch(JSON.stringify(result.body), /private-token/);
});

test("GET is refused", async t => {
  assert.equal((await request(t, cloudflare, {room}, "GET")).code, 405);
});
