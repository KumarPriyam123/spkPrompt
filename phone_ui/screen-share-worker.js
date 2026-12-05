/* Screen cropping runs independently of the sender tab's rendering loop. */
// Keep these in step with screen-share.js.
const MAX_PIXELS = 1920 * 1200;
const MIN_FRAME_GAP = 30000; // µs, about 30 frames a second
let region = null;
let latest = null;
let writer = null;
let clock = null;
let lastTimestamp = -Infinity;
const canvas = new OffscreenCanvas(2, 2);
const ctx = canvas.getContext("2d", {alpha: false});

const even = value => Math.max(2, Math.round(value / 2) * 2);

/* The snip at its own pixel size: never enlarged, only shrunk past MAX_PIXELS. */
function cropBox(selection, sourceWidth, sourceHeight) {
  const [x, y, w, h] = selection || [0, 0, 1, 1];
  const sw = sourceWidth * w;
  const sh = sourceHeight * h;
  if (sw < 1 || sh < 1) return null;
  const scale = Math.min(1, Math.sqrt(MAX_PIXELS / (sw * sh)));
  return {sx: sourceWidth * x, sy: sourceHeight * y, sw, sh, width: even(sw * scale), height: even(sh * scale)};
}

function draw(force = false) {
  if (!latest || !writer) return;
  const timestamp = Math.max(latest.timestamp,
    clock.timestamp + Math.round((performance.now() - clock.received) * 1000));
  // Drop frames instead of queueing them, so the video never lags behind.
  if (!force && (timestamp - lastTimestamp < MIN_FRAME_GAP || writer.desiredSize <= 0)) return;
  const box = cropBox(region, latest.displayWidth, latest.displayHeight);
  if (!box) return;
  lastTimestamp = Math.max(lastTimestamp + 1, timestamp);
  if (canvas.width !== box.width || canvas.height !== box.height) {
    canvas.width = box.width;
    canvas.height = box.height;
  }
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(latest, box.sx, box.sy, box.sw, box.sh, 0, 0, box.width, box.height);
  const frame = new VideoFrame(canvas, {timestamp: lastTimestamp});
  writer.write(frame).catch(() => self.postMessage("Screen processing stopped."))
    .finally(() => frame.close());
}

self.onmessage = async ({data}) => {
  region = data.region;
  if (data.type === "region") {
    draw(true);
    return;
  }
  const reader = data.input.getReader();
  writer = data.output.getWriter();
  // A still screen sends no new frames; repeat the last one now and then so
  // the presenter's picture recovers quickly from lost packets.
  const refresh = setInterval(draw, 500);
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      latest?.close();
      latest = value;
      clock ||= {timestamp: latest.timestamp, received: performance.now()};
      draw();
    }
  } catch {
    self.postMessage("Screen processing stopped.");
  } finally {
    clearInterval(refresh);
    latest?.close();
    latest = null;
    await writer.close().catch(() => {});
  }
};
