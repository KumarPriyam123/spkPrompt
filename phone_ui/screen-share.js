(() => {
  "use strict";
  const element = name => document.getElementById("share-" + name);
  const dialog = element("dialog");
  const preview = element("preview");
  const box = element("box");
  const pick = element("pick");
  const start = element("start");
  const full = element("full");
  const launch = element("launch");
  const monitor = element("monitor");
  const floating = element("float");
  const status = element("status");
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const lease = 60000;
  // Keep MAX_PIXELS in step with screen-share-worker.js. The overlay panel
  // never shows more, so the bitrate goes into sharper detail instead.
  const MAX_PIXELS = 1920 * 1200;
  const MAX_BITRATE = 6000000;
  // Chrome reads these from the answer: start sharp, and never drop so low
  // that text turns to mush while the bandwidth estimate catches up.
  const BITRATE_HINTS = "x-google-start-bitrate=2500;x-google-min-bitrate=800;x-google-max-bitrate=6000";
  const FULL_SOURCE = [0, 0, 1, 1];
  const documentPip = window.documentPictureInPicture;
  let capture = null;
  let share = null;
  let region = null;
  let dragging = false;
  let pickerPending = false;
  let floatView = null;
  let statusText = "";

  const message = text => {
    statusText = text;
    if (status.textContent !== text) status.textContent = text;
    if (floatView && floatView.state.textContent !== text) floatView.state.textContent = text;
  };
  const sourceSurface = () => capture?.getVideoTracks()[0]?.getSettings().displaySurface;
  const floatOpen = () => !!floatView || document.pictureInPictureElement === monitor;

  function updateControls() {
    const ready = !!capture && preview.videoWidth > 0;
    const live = !!share?.connection?.connectedAt;
    const entireDisplay = sourceSurface() === "monitor";
    const videoFloat = document.pictureInPictureEnabled && typeof monitor.requestPictureInPicture === "function";
    pick.hidden = !!share;
    pick.disabled = pickerPending;
    pick.textContent = ready ? "Change source" : "Choose what to share";
    pick.classList.toggle("primary", !ready);
    start.hidden = !!share;
    start.disabled = !ready;
    start.textContent = region ? "Share snip" : "Start sharing";
    full.hidden = !region;
    element("stage").hidden = !capture;
    element("minimize").hidden = !share;
    floating.hidden = !share || !(documentPip || (live && videoFloat && !entireDisplay));
    floating.disabled = !documentPip && !monitor.videoWidth;
    floating.textContent = floatOpen() ? "Close floating view" : "Floating view";
    element("close").textContent = share ? "Stop sharing" : "Close";
    element("close").classList.toggle("primary", !!share);
    element("tip").textContent = !ready ? "Choose the tab or window you want the presenter to see."
      : (share ? "The yellow box shows what the presenter sees. Drag on the preview to change it."
        : "Drag on the preview to share only part of it. Reset snip restores the full source.")
        + (entireDisplay ? " Your whole display includes this window: hide controls before switching to what you want to show." : "");
    if (floatView) {
      floatView.dot.style.background = live ? "#ff5b5b" : "#ffb020";
      floatView.reset.hidden = !region;
      floatView.hint.textContent = entireDisplay
        ? "Your whole display is shared, this window too. Keep it outside the yellow box."
        : "Yellow box = what the presenter sees. Drag here to change it.";
    }
    launch.dataset.live = String(live);
    launch.textContent = share ? "Manage screen share" : "Share my screen";
    if (!dragging) outline();
  }

  /* Box what the presenter sees, in the dialog and the floating view. While
     sharing the full source, the box frames the whole picture. */
  function outline(selection = region) {
    const shown = selection || (share ? FULL_SOURCE : null);
    for (const target of [box, floatView?.box]) {
      if (!target) continue;
      target.hidden = !shown;
      if (!shown) continue;
      ["left", "top", "width", "height"].forEach((key, index) => {
        target.style[key] = shown[index] * 100 + "%";
      });
      target.dataset.label = share && !dragging ? "Visible to presenter" : "";
    }
  }

  const FLOAT_CSS = `
    *, *::before, *::after { box-sizing: border-box; margin: 0; }
    html, body { height: 100%; }
    body { display: flex; flex-direction: column; overflow: hidden; background: #0b0d12; color: #e8eaf0;
      font: 12px/1.35 system-ui, sans-serif; }
    header { display: flex; align-items: center; gap: 6px; padding: 6px 8px; }
    .dot { flex: none; width: 8px; height: 8px; border-radius: 50%; background: #ff5b5b; }
    .state { flex: 1; min-width: 0; overflow: hidden; color: #c9cdd8; text-overflow: ellipsis; white-space: nowrap; }
    button { flex: none; padding: 4px 9px; border: 1px solid #3a3f4d; border-radius: 6px; background: #1d212b;
      color: inherit; font: inherit; cursor: pointer; }
    button:hover { background: #2a2f3b; }
    main { flex: 1; min-height: 0; display: grid; place-items: center; padding: 0 8px; }
    .stage { position: relative; overflow: hidden; background: #000; }
    video { display: block; max-width: calc(100vw - 16px); max-height: calc(100vh - 68px);
      cursor: crosshair; touch-action: none; }
    .box { position: absolute; border: 2px solid #ffe367; box-shadow: 0 0 0 100vmax #000a; pointer-events: none; }
    .box[data-label]:not([data-label=""])::after { content: attr(data-label); position: absolute; left: 0; top: 0;
      padding: 1px 5px; background: #ffe367; color: #111; font-size: 11px; font-weight: 600; white-space: nowrap; }
    .hint { padding: 5px 8px 7px; color: #9aa0ad; font-size: 11px; }`;
  const FLOAT_HTML = `
    <header><span class="dot"></span><span class="state"></span>
      <button type="button" class="reset" hidden>Full source</button>
      <button type="button" class="stop">Stop</button></header>
    <main><div class="stage"><video muted autoplay playsinline></video><div class="box" hidden></div></div></main>
    <p class="hint"></p>`;

  /* An always-on-top window that stays visible in every tab: the whole
     source, with the part the presenter sees boxed in yellow. */
  function buildFloatView(win) {
    const doc = win.document;
    const style = doc.createElement("style");
    style.textContent = FLOAT_CSS;
    doc.head.append(style);
    doc.title = "Visible to presenter";
    doc.body.innerHTML = FLOAT_HTML;
    const find = selector => doc.querySelector(selector);
    const view = {win, dot: find(".dot"), box: find(".box"), state: find(".state"), hint: find(".hint"), reset: find(".reset")};
    const video = find("video");
    video.srcObject = capture;
    video.play().catch(() => {});
    enableSnipping(video);
    view.reset.onclick = () => selectRegion(null);
    find(".stop").onclick = () => window.closeScreenShare();
    win.addEventListener("pagehide", () => {
      if (floatView !== view) return;
      floatView = null;
      updateControls();
    });
    return view;
  }

  /* Must run inside a click: browsers only open floating windows then. */
  async function openFloating() {
    if (!share || floatOpen()) return;
    if (!documentPip) {
      if (monitor.videoWidth) await monitor.requestPictureInPicture();
      return;
    }
    const win = await documentPip.requestWindow({width: 420, height: 300});
    if (!share || floatView) {
      win.close();
      return;
    }
    floatView = buildFloatView(win);
    message(statusText);
    updateControls();
  }

  function closeFloating() {
    if (floatView) {
      const {win} = floatView;
      floatView = null;
      win.close();
    }
    if (document.pictureInPictureElement === monitor) {
      document.exitPictureInPicture().catch(() => {});
    }
    monitor.srcObject = null;
  }

  monitor.onloadedmetadata = updateControls;
  monitor.addEventListener("enterpictureinpicture", updateControls);
  monitor.addEventListener("leavepictureinpicture", updateControls);
  floating.onclick = async () => {
    try {
      if (floatView) {
        floatView.win.close();
      } else if (document.pictureInPictureElement === monitor) {
        await document.exitPictureInPicture();
      } else {
        await openFloating();
        if (share) dialog.close();
      }
    } catch {
      message("The browser could not open the floating view. You can still hide these controls and switch tabs.");
    }
  };

  async function relayServers(signal) {
    try {
      const response = await fetch(new URL("api/ice", location.href), {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({room: connectedFirebaseUrl}),
        signal: AbortSignal.any([signal, AbortSignal.timeout(5000)])
      });
      if (response.ok) {
        const {iceServers} = await response.json();
        if (Array.isArray(iceServers)) return iceServers;
      }
    } catch { /* Hosts without a relay can still connect directly. */ }
    return [];
  }

  function firebaseError(action, status) {
    const error = Error("Firebase could not " + action + " (" + status + ").");
    error.retryable = status >= 500 || status === 429;
    return error;
  }

  async function readSignal(url, etag = false, stop) {
    const headers = etag ? {"X-Firebase-ETag": "true"} : {};
    const timeout = AbortSignal.timeout(5500);
    const signal = stop ? AbortSignal.any([stop, timeout]) : timeout;
    const response = await fetch(url, {headers, cache: "no-store", signal});
    if (!response.ok) throw firebaseError("read the screen sharing session", response.status);
    return {value: await response.json(), etag: response.headers.get("ETag")};
  }

  async function writeSignal(url, etag, value) {
    if (!etag) throw Error("Firebase did not return a screen sharing update token.");
    const response = await fetch(url, {
      method: "PUT", headers: {"If-Match": etag, "Content-Type": "application/json"},
      body: JSON.stringify(value), keepalive: value === null, signal: AbortSignal.timeout(6500)
    });
    if (response.status === 412) return false;
    if (!response.ok) throw firebaseError("update the screen share", response.status);
    return true;
  }

  async function clearSignal(current) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const {value, etag} = await readSignal(current.url, true);
      // A timed-out PUT may have landed, or the previous attempt may still own it.
      if (value?.session !== current.session) return;
      if (await writeSignal(current.url, etag, null)) return;
    }
  }

  /* Wakes the signalling loop the moment Firebase or the connection changes,
     so the overlay's answer is picked up at once instead of on the next poll. */
  function doorbell(url) {
    let waiting = null;
    let pending = false;
    let source = null;
    const ring = () => {
      if (waiting) waiting();
      else pending = true;
    };
    try {
      source = new EventSource(url);
      source.addEventListener("put", ring);
      source.addEventListener("patch", ring);
    } catch { /* Polling alone still works. */ }
    return {
      ring,
      wait: ms => new Promise(resolve => {
        if (pending) {
          pending = false;
          resolve();
          return;
        }
        const done = () => {
          clearTimeout(timer);
          waiting = null;
          resolve();
        };
        const timer = setTimeout(done, ms);
        waiting = done;
      }),
      quiet: () => {
        source?.close();
        source = null;
        waiting?.();
      }
    };
  }

  function stopShare(current) {
    if (share !== current) return;
    share = null;
    current.stop.abort();
    if (current.connection) {
      current.connection.peer.onconnectionstatechange = null;
      current.connection.bell.quiet();
      current.connection.peer.close();
    }
    closeFloating();
    current.crop?.stop();
    updateControls();
  }

  function stopCapture() {
    if (share) stopShare(share);
    closeFloating();
    capture?.getTracks().forEach(track => track.stop());
    capture = region = null;
    dragging = false;
    preview.srcObject = null;
    box.hidden = true;
    updateControls();
  }

  window.openScreenShare = () => {
    if (mode !== "firebase" || !connectedFirebaseUrl) {
      return showToast("Connect with Firebase to share your screen.");
    }
    if (!navigator.mediaDevices?.getDisplayMedia) {
      return showToast("Use a desktop browser for live sharing, or add a screenshot with the image button.");
    }
    if (!dialog.open) dialog.showModal();
    if (!capture) message("Choose a source to preview it before going live.");
    updateControls();
  };
  window.closeScreenShare = () => {
    if (dialog.open) dialog.close();
    stopCapture();
  };
  dialog.addEventListener("cancel", () => {
    if (!share) stopCapture();
  });
  element("minimize").onclick = () => {
    // Switching away hides this dialog, so keep the visible area on screen.
    if (share && documentPip && !floatView) openFloating().catch(() => {});
    dialog.close();
  };
  element("close").onclick = window.closeScreenShare;
  window.addEventListener("pagehide", window.closeScreenShare);

  pick.onclick = async () => {
    stopCapture();
    pickerPending = true;
    updateControls();
    try {
      // Capture at the source's own resolution so snips stay sharp; the
      // full-source stream is scaled down when it is sent.
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: {frameRate: {ideal: 30, max: 30}, width: {max: 3840}, height: {max: 2160}},
        audio: false,
        selfBrowserSurface: "exclude",
        surfaceSwitching: "include",
        monitorTypeSurfaces: "include"
      });
      if (!dialog.open) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      const [track] = stream.getVideoTracks();
      // Tells the encoder this is text: keep resolution, drop frames instead.
      if ("contentHint" in track) track.contentHint = "detail";
      capture = preview.srcObject = stream;
      updateControls();
      track.onended = () => {
        if (stream !== capture) return;
        stopCapture();
        message("Screen capture ended. Choose a screen to share again.");
      };
      await preview.play();
      message("Preview only. Click Start sharing to send it to the Windows overlay.");
    } catch (error) {
      stopCapture();
      if (dialog.open) message(error.name === "NotAllowedError" ? "Screen selection cancelled." : error.message);
    } finally {
      pickerPending = false;
      updateControls();
    }
  };

  function selectRegion(next) {
    region = next;
    outline(region);
    updateControls();
    const current = share;
    if (!current) message(next
      ? "Preview only. Click Share snip to send the selected region to the overlay."
      : "Preview only. Click Start sharing to send it to the Windows overlay.");
    const connection = current?.connection;
    if (connection?.sender) updateTrack(current, connection).catch(error => {
      if (share?.connection === connection) {
        stopShare(current);
        message(error.message);
      }
    });
  }

  /* Drag on a video showing the whole source to choose what is shared. */
  function enableSnipping(surface) {
    let drag = null;
    const clamp = value => Math.max(0, Math.min(1, value));
    const point = event => {
      const rect = surface.getBoundingClientRect();
      return [clamp((event.clientX - rect.left) / rect.width), clamp((event.clientY - rect.top) / rect.height)];
    };
    const selectionAt = event => {
      const [x, y] = point(event);
      return [Math.min(x, drag.x), Math.min(y, drag.y), Math.abs(x - drag.x), Math.abs(y - drag.y)];
    };
    const finish = () => {
      drag = null;
      dragging = false;
    };
    surface.onpointerdown = event => {
      if (!capture || !surface.videoWidth || !event.isPrimary || event.button !== 0) return;
      const [x, y] = point(event);
      drag = {x, y, id: event.pointerId};
      dragging = true;
      surface.setPointerCapture(event.pointerId);
    };
    surface.onpointermove = event => {
      if (drag?.id === event.pointerId) outline(selectionAt(event));
    };
    surface.onpointerup = event => {
      if (drag?.id !== event.pointerId) return;
      const next = selectionAt(event);
      finish();
      if (next[2] * surface.videoWidth >= 8 && next[3] * surface.videoHeight >= 8) selectRegion(next);
      else outline(region);
    };
    surface.onlostpointercapture = event => {
      if (drag?.id !== event.pointerId) return;
      finish();
      outline(region);
    };
  }

  preview.onloadedmetadata = updateControls;
  enableSnipping(preview);
  full.onclick = () => selectRegion(null);

  const even = value => Math.max(2, Math.round(value / 2) * 2);

  /* The snip at its own pixel size: never enlarged, only shrunk past MAX_PIXELS. */
  function cropBox(selection, sourceWidth, sourceHeight) {
    const [x, y, w, h] = selection || FULL_SOURCE;
    const sw = sourceWidth * w;
    const sh = sourceHeight * h;
    if (sw < 1 || sh < 1) return null;
    const scale = Math.min(1, Math.sqrt(MAX_PIXELS / (sw * sh)));
    return {sx: sourceWidth * x, sy: sourceHeight * y, sw, sh, width: even(sw * scale), height: even(sh * scale)};
  }

  function startCrop(track) {
    if (window.MediaStreamTrackProcessor && window.MediaStreamTrackGenerator && window.OffscreenCanvas) {
      const worker = new Worker(new URL("screen-share-worker.js?v=5", location.href));
      const input = track.clone();
      const generated = new MediaStreamTrackGenerator({kind: "video"});
      generated.contentHint = "detail";
      const stop = () => { worker.terminate(); input.stop(); generated.stop(); };
      try {
        const readable = new MediaStreamTrackProcessor({track: input, maxBufferSize: 1}).readable;
        const writable = generated.writable;
        worker.postMessage({type: "start", input: readable, output: writable, region}, [readable, writable]);
        worker.onmessage = worker.onerror = () => {
          if (share?.crop?.track === generated) {
            stopShare(share);
            message("Snip processing stopped. Start sharing again.");
          }
        };
        return {track: generated, stop, update: next => worker.postMessage({type: "region", region: next})};
      } catch {
        stop();
      }
    }

    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d", {alpha: false});
    let selection = region;
    function draw() {
      const crop = cropBox(selection, preview.videoWidth, preview.videoHeight);
      if (!crop) return;
      if (canvas.width !== crop.width || canvas.height !== crop.height) {
        canvas.width = crop.width;
        canvas.height = crop.height;
      }
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(preview, crop.sx, crop.sy, crop.sw, crop.sh, 0, 0, crop.width, crop.height);
    }
    draw();
    const [cropped] = canvas.captureStream(30).getVideoTracks();
    cropped.contentHint = "detail";
    const timer = setInterval(draw, 33);
    return {track: cropped, stop: () => {clearInterval(timer); cropped.stop();},
      update: next => {selection = next; draw();}};
  }

  function currentTrack(current) {
    if (!region) return current.source;
    if (!current.crop) current.crop = startCrop(current.source);
    else current.crop.update(region);
    return current.crop.track;
  }

  /* Send the full source at no more than MAX_PIXELS (snips are already sized),
     and ask the encoder to keep resolution and drop frames when squeezed. */
  async function tuneSender(current) {
    const track = current.sender.track;
    if (!track) return;
    const {width = 0, height = 0} = track === current.source ? track.getSettings() : {};
    const scale = width * height > MAX_PIXELS ? Math.sqrt(width * height / MAX_PIXELS) : 1;
    const tuned = track.id + "@" + scale.toFixed(2);
    if (current.tuned === tuned) return;
    const params = current.sender.getParameters();
    const [encoding] = params.encodings || [];
    if (!encoding) return;
    encoding.scaleResolutionDownBy = scale;
    encoding.maxBitrate = MAX_BITRATE;
    encoding.maxFramerate = 30;
    params.degradationPreference = "maintain-resolution";
    try {
      await current.sender.setParameters(params);
      current.tuned = tuned;
    } catch { /* The browser's defaults still work. */ }
  }

  async function updateTrack(current, connection) {
    const track = currentTrack(current);
    await connection.sender.replaceTrack(track);
    await tuneSender(connection);
    if (share?.connection !== connection) return;
    if (monitor.srcObject) monitor.srcObject = new MediaStream([track]);
    if (!region && connection.sender.track === current.source) {
      current.crop?.stop();
      current.crop = null;
    }
  }

  /* Add the bitrate hints to every video codec in the overlay's answer. */
  function tuneAnswer(sdp) {
    const lines = sdp.split("\r\n");
    const codecs = new Set();
    const withParams = new Set();
    let video = false;
    for (const line of lines) {
      if (line.startsWith("m=")) video = line.startsWith("m=video");
      const rtpmap = video && /^a=rtpmap:(\d+) (VP8|VP9|H264|AV1)\/90000/i.exec(line);
      if (rtpmap) codecs.add(rtpmap[1]);
      const fmtp = /^a=fmtp:(\d+) /.exec(line);
      if (fmtp) withParams.add(fmtp[1]);
    }
    return lines.flatMap(line => {
      const fmtp = /^a=fmtp:(\d+) /.exec(line);
      if (fmtp && codecs.has(fmtp[1])) return [line + ";" + BITRATE_HINTS];
      const rtpmap = /^a=rtpmap:(\d+) /.exec(line);
      if (rtpmap && codecs.has(rtpmap[1]) && !withParams.has(rtpmap[1])) {
        return [line, "a=fmtp:" + rtpmap[1] + " " + BITRATE_HINTS];
      }
      return [line];
    }).join("\r\n");
  }

  /* "1920×1080 · 30 fps · 2.4 Mbps", from what the browser is really sending. */
  async function readStats(current) {
    let sent = null;
    const stats = await current.peer.getStats();
    let pair;
    stats.forEach(entry => {
      if (entry.type === "outbound-rtp" && entry.kind === "video") sent = entry;
      if (entry.type === "transport" && entry.selectedCandidatePairId) pair = stats.get(entry.selectedCandidatePairId);
      if (entry.type === "candidate-pair" && entry.selected) pair = entry;
    });
    if (!sent) return "";
    const before = current.sent;
    current.sent = {bytes: sent.bytesSent, time: sent.timestamp};
    const parts = [];
    if (sent.frameWidth) parts.push(sent.frameWidth + "×" + sent.frameHeight);
    if (sent.framesPerSecond != null) parts.push(Math.round(sent.framesPerSecond) + " fps");
    if (before && sent.timestamp > before.time) {
      parts.push(((sent.bytesSent - before.bytes) * 8 / (sent.timestamp - before.time) / 1000).toFixed(1) + " Mbps");
    }
    const limit = {bandwidth: "network", cpu: "CPU"}[sent.qualityLimitationReason];
    if (limit) parts.push("limited by " + limit);
    if (pair && [pair.localCandidateId, pair.remoteCandidateId].some(id => stats.get(id)?.candidateType === "relay")) {
      parts.push("via relay");
    }
    return parts.join(" · ");
  }

  /* aiortc on the overlay cannot take candidates later, so the offer must
     carry them. With TURN, wait for a relay even if STUN succeeds first.
     UDP-blocked networks may never produce a public address from STUN. */
  function iceReady(peer, relay) {
    const wanted = relay ? / typ relay\b/ : / typ srflx\b/;
    let seenAt = 0;
    const seen = event => {
      if (!seenAt && wanted.test(event.candidate?.candidate || "")) seenAt = Date.now();
    };
    peer.addEventListener("icecandidate", seen);
    return async () => {
      const started = Date.now();
      try {
        while (peer.iceGatheringState !== "complete") {
          if (peer.signalingState === "closed") throw Error("Screen sharing stopped.");
          const now = Date.now();
          if ((seenAt && now - seenAt >= 250) || now - started >= (relay ? 6000 : 4000)) break;
          await sleep(50);
        }
      } finally {
        peer.removeEventListener("icecandidate", seen);
      }
    };
  }

  const offline = "You are offline. Sharing resumes when the network is back.";
  const delays = [0, 1000, 2000, 4000, 8000, 10000];

  function reconnecting(current) {
    if (!navigator.onLine) return offline;
    return current.everConnected ? "Connection lost. Reconnecting…" : "Could not connect yet. Trying again…";
  }

  async function waitForNetwork(current, delay) {
    const {signal} = current.stop;
    while (!signal.aborted && (delay || !navigator.onLine)) {
      if (!navigator.onLine) message(offline);
      await new Promise(resolve => {
        const done = () => {
          clearTimeout(timer);
          window.removeEventListener("online", done);
          window.removeEventListener("offline", done);
          signal.removeEventListener("abort", done);
          resolve();
        };
        const timer = setTimeout(done, navigator.onLine ? delay : 10000);
        window.addEventListener("online", done);
        window.addEventListener("offline", done);
        signal.addEventListener("abort", done);
      });
      delay = 0;
    }
  }

  function retryable(error) {
    return error.retryable || error instanceof TypeError || error.name === "TimeoutError";
  }

  function checkOwner(current, value, claiming = false) {
    if (value?.session === current.session) {
      // The presenter may have dismissed the previous offer during backoff.
      if (value.dismissed === true || value.error === "The presenter closed the shared screen.") {
        throw Error(value.error || "The presenter closed the shared screen.");
      }
    } else if (value && !value.error && value.expires > Date.now()) {
      if (!claiming) throw Error("The screen share ended. Start sharing again.");
      throw Error("Someone is already sharing to this overlay. Try again after they stop.");
    }
  }

  async function claimSignal(current, connection) {
    const {value, etag} = await readSignal(current.url, true, current.stop.signal);
    if (share !== current) return false;
    checkOwner(current, value, true);
    const record = {
      id: connection.id, session: current.session, attempt: current.attempt,
      offer: connection.peer.localDescription.sdp, expires: Date.now() + lease
    };
    if (connection.relays.length) record.ice = connection.relays;
    current.claimAttempted = true;
    return writeSignal(current.url, etag, record);
  }

  async function keepSharing(current, connection) {
    const {peer, bell} = connection;
    const started = Date.now();
    let lastRenewed = started;
    let firebaseDown = false;
    while (share === current) {
      if (peer.connectionState === "failed" ||
          (connection.disconnectedAt && Date.now() - connection.disconnectedAt > 5000)) return;
      const renew = Date.now() - lastRenewed >= 12000;
      let value;
      try {
        const result = await readSignal(current.url, renew, current.stop.signal);
        if (share !== current) return;
        value = result.value;
        checkOwner(current, value);
        if (value?.id !== connection.id) return;
        // After a Firebase outage, renew our own lease if video is still flowing.
        const recovering = firebaseDown && peer.connectionState === "connected";
        if (value.error || (value.expires <= Date.now() && !recovering)) {
          connection.answered ||= !!value.answer;
          return;
        }
        if (renew) {
          // If the overlay just wrote its answer, read it before trying again.
          if (!await writeSignal(current.url, result.etag, {...value, expires: Date.now() + lease})) continue;
          lastRenewed = Date.now();
        }
        firebaseDown = false;
      } catch (error) {
        if (!retryable(error)) throw error;
        if (peer.connectionState !== "connected") return;
        firebaseDown = true;
      }
      if (share !== current) return;
      if (!connection.answered && value?.answer) {
        connection.answered = true;
        await peer.setRemoteDescription({type: "answer", sdp: tuneAnswer(value.answer)});
        await tuneSender(connection);
      }
      const state = peer.connectionState;
      if (!connection.answered && Date.now() - started >= (current.everConnected ? 20000 : 30000)) {
        if (current.everConnected) return;
        throw Error("The overlay did not connect. Check that the updated overlay is open and connected to this Firebase database.");
      }
      if (state === "connected") {
        // Live: slow polling is enough from here, so free the push stream.
        bell.quiet();
        if (!documentPip && !monitor.srcObject && document.pictureInPictureEnabled &&
            sourceSurface() !== "monitor") {
          monitor.srcObject = new MediaStream([connection.sender.track]);
        }
        await tuneSender(connection);
        const stats = await readStats(connection).catch(() => "");
        if (share !== current) return;
        if (peer.connectionState === "connected") {
          message(stats ? "Sharing live · " + stats : "Sharing live with the Windows overlay.");
        }
      }
      await bell.wait(state === "connected" ? 2500 : 500);
    }
  }

  function markDisconnected(current, connection) {
    if (connection.connectedAt && Date.now() - connection.connectedAt >= 10000) current.retries = 0;
    connection.connectedAt = 0;
  }

  function connectionChanged(current, connection) {
    const state = connection.peer.connectionState;
    const now = Date.now();
    if (state === "connected") {
      current.everConnected = true;
      connection.connectedAt ||= now;
      message("Sharing live with the Windows overlay.");
    } else {
      markDisconnected(current, connection);
      if (state === "disconnected" || state === "failed") message(reconnecting(current));
    }
    connection.disconnectedAt = state === "disconnected" ? connection.disconnectedAt || now : 0;
    updateControls();
    connection.bell.ring();
  }

  async function connect(current, relays) {
    const stun = [{urls: "stun:stun.l.google.com:19302"}, {urls: "stun:stun.cloudflare.com:3478"}];
    let peer;
    try {
      peer = new RTCPeerConnection({iceServers: [...stun, ...relays]});
    } catch (error) {
      if (!relays.length) throw error;
      // A malformed TURN URL can make the browser reject the whole list.
      relays = [];
      peer = new RTCPeerConnection({iceServers: stun});
    }
    // Hidden tabs throttle timers without a peer. Keep the old one until now.
    current.connection?.peer.close();
    const connection = current.connection = {
      id: crypto.randomUUID(), peer, relays, bell: doorbell(current.url), source: current.source
    };
    peer.onconnectionstatechange = () => connectionChanged(current, connection);
    connection.sender = peer.addTransceiver(currentTrack(current), {
      direction: "sendonly", sendEncodings: [{maxBitrate: MAX_BITRATE, maxFramerate: 30}]
    }).sender;
    const gathered = iceReady(peer, relays.length > 0);
    await peer.setLocalDescription(await peer.createOffer());
    await gathered();
    if (share !== current) return;
    try {
      if (!await claimSignal(current, connection)) return;
    } catch (error) {
      if (retryable(error)) return;
      throw error;
    }
    await keepSharing(current, connection);
  }

  async function startSharing(current) {
    try {
      let delay = 0;
      while (share === current) {
        await waitForNetwork(current, delay);
        if (share !== current) return;
        delay = 0;
        message(current.attempt ? reconnecting(current) : "Connecting to the overlay…");
        const relays = await relayServers(current.stop.signal);
        if (share !== current) return;
        if (!navigator.onLine) continue;
        await connect(current, relays);
        if (share !== current) return;
        const connection = current.connection;
        connection.peer.onconnectionstatechange = null;
        connection.bell.quiet();
        markDisconnected(current, connection);
        if (connection.answered && !current.everConnected) {
          current.unconnected++;
          if (current.unconnected >= (connection.relays.length ? 4 : 2)) {
            throw Error("The two networks could not connect." + (connection.relays.length ? ""
              : " Set up a relay: see 'Sharing across different networks' in the README."));
          }
        }
        current.attempt++;
        delay = delays[Math.min(current.retries++, delays.length - 1)];
        message(reconnecting(current));
        updateControls();
      }
    } catch (error) {
      if (share === current) {
        if (dialog.open) {
          stopShare(current);
          message(error.message);
        } else {
          stopCapture();
          showToast(error.message, "warn");
        }
      }
    } finally {
      // Let an in-flight conditional PUT settle before checking ownership.
      if (current.claimAttempted) {
        try { await clearSignal(current); }
        catch { /* The lease expires if the browser cannot reach Firebase. */ }
      }
    }
  }

  start.onclick = () => {
    if (share || !capture || !preview.videoWidth) return;
    const current = share = {
      session: crypto.randomUUID(), attempt: 0, retries: 0, unconnected: 0, everConnected: false,
      url: connectedFirebaseUrl + "/overlay/screen_share.json", stop: new AbortController(),
      source: capture.getVideoTracks()[0]
    };
    updateControls();
    // Open the visible-area window now, while this click still allows it.
    if (documentPip) openFloating().catch(() => {});
    startSharing(current);
  };
})();
