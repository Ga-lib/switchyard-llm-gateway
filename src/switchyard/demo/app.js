const $ = (id) => document.getElementById(id);
const NAMES = {
  groq: "Groq", gemini: "Gemini", cloudflare: "Cloudflare", openrouter: "OpenRouter",
  openai: "OpenAI", anthropic: "Anthropic", ollama: "Ollama",
};
const REASONS = {
  simulated_outage: "you broke it",
  circuit_open: "skipped, it failed a moment ago",
  timeout: "took too long",
  connection: "could not be reached",
  http_429: "has used up its free quota",
  unsupported: "cannot do this",
};
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const nameOf = (id) => NAMES[id] ?? id;

let providers = []; // {id, open, broken, element, route, train}

/* The panel */

async function load() {
  const { models } = await (await fetch("/status")).json();
  providers = models.smart.map((r) => ({ id: r.provider, open: r.circuit === "open", broken: false }));
  if (!providers.length) throw new Error("no providers");
  $("providers").replaceChildren(...providers.map(row));
  drawTracks();
}

function row(provider) {
  const li = document.createElement("li");
  li.innerHTML = `<span class="lamp"></span><span class="who"><b></b><span class="state"></span></span><button type="button" class="lever"></button>`;
  li.querySelector("b").textContent = nameOf(provider.id);
  li.querySelector("button").onclick = () => {
    provider.broken = !provider.broken;
    rest(provider);
  };
  provider.element = li;
  rest(provider);
  return li;
}

function show(provider, state, text) {
  provider.element.dataset.state = state;
  provider.element.querySelector(".state").textContent = text;
}

function rest(provider) {
  if (provider.broken) show(provider, "broken", "Broken by you");
  else if (provider.open) show(provider, "skipped", "Skipped for now");
  else show(provider, "clear", "Ready");
  const lever = provider.element.querySelector("button");
  lever.textContent = provider.broken ? "Repair" : "Break";
  lever.setAttribute("aria-label", `Break ${nameOf(provider.id)}`);
  lever.setAttribute("aria-pressed", provider.broken);
}

/* A yard ladder: one diagonal leaves the main line, and each track branches off it. */
function drawTracks() {
  if (!providers.length) return;
  const svg = $("tracks");
  const height = providers[0].element.offsetHeight;
  const width = svg.parentElement.clientWidth - $("providers").offsetWidth;
  const drop = height * (providers.length - 1);
  const start = Math.max(10, width * 0.14);
  const slope = Math.min(1, (width * 0.72 - start) / Math.max(drop, 1));
  const line = (i) => {
    const y = height / 2 + i * height;
    return i ? `M0 ${height / 2}H${start}L${start + i * height * slope} ${y}H${width}` : `M0 ${y}H${width}`;
  };
  const add = (kind, i) => {
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("class", kind);
    path.setAttribute("d", line(i));
    return path;
  };
  const wasSet = providers.map((p) => p.route?.classList.contains("set"));
  providers.forEach((p, i) => {
    p.route = add("route", i);
    p.train = add("train", i);
    p.route.classList.toggle("set", Boolean(wasSet[i]));
  });
  svg.replaceChildren(
    ...providers.map((_, i) => add("rail", i)),
    ...providers.map((p) => p.route),
    ...providers.map((p) => p.train),
  );
}

async function run(provider, reverse = false) {
  if (calm.matches || document.hidden) return;
  const length = provider.train.getTotalLength();
  const train = Math.min(44, length / 3);
  provider.train.style.strokeDasharray = `${train} ${length * 2}`;
  const frames = [
    { strokeDashoffset: 0, opacity: 1 },
    { strokeDashoffset: train - length, opacity: 1 },
  ];
  if (reverse) frames.reverse();
  const trip = provider.train.animate(frames, { duration: reverse ? 320 : 520, easing: "ease-in-out" });
  // Browsers pause animations in hidden tabs, and the answer waits for the train.
  const hurry = () => { if (document.hidden) trip.finish(); };
  document.addEventListener("visibilitychange", hurry);
  await trip.finished;
  document.removeEventListener("visibilitychange", hurry);
}

/* Replay what the gateway really did, in order. */
async function replay(attempts) {
  for (const { provider: id, outcome } of attempts) {
    const provider = providers.find((p) => p.id === id);
    const item = document.createElement("li");
    if (outcome === "ok") {
      provider?.route.classList.add("set");
      if (provider) await run(provider);
      if (provider) show(provider, "answered", "Answered");
      item.textContent = `${nameOf(id)}: answered`;
    } else {
      const reason = REASONS[outcome] ?? "failed";
      if (provider) {
        await run(provider);
        show(provider, provider.broken ? "broken" : outcome === "circuit_open" ? "skipped" : "failed",
          provider.broken ? "Broken by you" : outcome === "circuit_open" ? "Skipped for now" : "Failed");
        await run(provider, true);
      }
      item.textContent = `${nameOf(id)}: ${reason}`;
    }
    $("log").append(item);
  }
}

/* Asking */

$("form").onsubmit = async (event) => {
  event.preventDefault();
  if ($("send").disabled) return;
  $("send").disabled = true;
  $("send").textContent = "On its way…";
  $("result").hidden = false;
  $("answer").textContent = "Looking for a clear track…";
  $("log").replaceChildren();
  $("total").textContent = "";
  for (const provider of providers) {
    provider.route.classList.remove("set");
    rest(provider);
  }
  try {
    await ask($("question").value.trim());
  } catch {
    $("answer").textContent = "The connection to the gateway was lost. Send the question again.";
  } finally {
    $("send").disabled = false;
    $("send").textContent = "Send question";
  }
};

async function ask(question) {
  const started = performance.now();
  const broken = providers.filter((p) => p.broken).map((p) => p.id);
  const headers = { "Content-Type": "application/json" };
  if (broken.length) headers["X-Switchyard-Break"] = broken.join(",");
  const response = await fetch("/demo/chat", { method: "POST", headers, body: JSON.stringify({ question }) });
  const first = performance.now() - started;

  if (!response.ok) {
    const { error } = await response.json();
    await replay(error.attempts ?? []);
    $("answer").textContent = explain(error, response.headers.get("Retry-After"), broken);
    return;
  }

  const attempts = response.headers.get("X-Switchyard-Attempts").split(", ").map((part) => {
    const [provider, outcome] = part.split("=");
    return { provider, outcome };
  });
  // Collect words while the train is still moving, then show them.
  let text = "", failed = false, arrived = false;
  const draw = () => { if (arrived && text) $("answer").textContent = text; };
  const reading = (async () => {
    for await (const event of events(response.body)) {
      if (event.error) failed = true;
      text += event.choices?.[0]?.delta?.content ?? "";
      draw();
    }
  })();
  await Promise.all([reading, replay(attempts).then(() => { arrived = true; draw(); })]);
  if (failed) $("answer").textContent = `${text}\n\nThe provider stopped halfway. Send the question again.`.trim();
  else if (!text) $("answer").textContent = "The model sent an empty answer. Send the question again.";
  $("total").textContent = `First word after ${(first / 1000).toFixed(1)} seconds.`;
}

async function* events(body) {
  const reader = body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    const lines = buffer.split("\n");
    buffer = lines.pop();
    for (const line of lines) {
      if (line.startsWith("data: ") && line !== "data: [DONE]") yield JSON.parse(line.slice(6));
    }
  }
}

function explain(error, wait, broken) {
  switch (error.code) {
    case "rate_limited":
      return `Too many questions right now. The demo has a rate limit too. Try again in ${wait} seconds.`;
    case "budget_exceeded":
      return "The demo has used its budget for this month. That is the budget limit doing its job.";
    case "no_provider_available":
      return broken.length === providers.length
        ? "Every track is closed, so nobody could answer. Repair one and send again."
        : "No provider could answer. Repair one, or try again in a minute.";
    default:
      return error.message;
  }
}

$("origin").textContent = location.origin;
new ResizeObserver(drawTracks).observe($("tracks").parentElement);
$("send").disabled = true;
load()
  .then(() => { $("send").disabled = false; })
  .catch(() => {
    $("providers").innerHTML = `<li class="loading">No providers are connected. Reload the page to try again.</li>`;
  });
