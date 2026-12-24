#!/usr/bin/env python3
"""README illustrations for Conduit. One SVG per picture, 800 units wide; rendered to PNG at 2x.
All numbers come from bench/RESULTS.md, the README and the code."""
import os

OUT = os.path.dirname(os.path.abspath(__file__)) + "/svg"
os.makedirs(OUT, exist_ok=True)

GROUND, FLOW, MUTED, CORAL, LINE, HUB = "#06231F", "#BFF2DE", "#A9CFC1", "#FF6B4A", "#3E6F63", "#0F4A40"

DEFS = f"""<defs>
<pattern id="dots" width="32" height="32" patternUnits="userSpaceOnUse"><circle cx="2" cy="2" r="1.4" fill="{FLOW}" fill-opacity=".12"/></pattern>
<filter id="glow" x="-20%" y="-200%" width="140%" height="500%"><feGaussianBlur stdDeviation="6"/></filter>
<marker id="ar" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M1,1 L9,5 L1,9" fill="none" stroke="{FLOW}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></marker>
<marker id="arm" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M1,1 L9,5 L1,9" fill="none" stroke="#5E9A8A" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></marker>
<marker id="arc" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M1,1 L9,5 L1,9" fill="none" stroke="{CORAL}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></marker>
</defs>"""

STYLE = """<style>
text{font-family:"Avenir Next","Helvetica Neue",Arial,sans-serif;fill:#fff}
.mono{font-family:"SF Mono",Menlo,Monaco,monospace}
.title{font-family:"Avenir Next Condensed","Arial Narrow",Impact,sans-serif;font-weight:800;font-size:46px;letter-spacing:-.3px}
.sub{font-size:17px;fill:#A9CFC1;font-weight:500}
.cap{font-size:15px;fill:#A9CFC1}
.b{font-weight:800}
</style>"""


def box(x, y, w, h, title, sub=None, kind="plain", fs=20, mono=False):
    fill, stroke, sw = {"plain": (GROUND, FLOW, 2), "hub": (HUB, FLOW, 2.2), "dim": (GROUND, LINE, 1.8),
                        "bad": (GROUND, CORAL, 2.2), "good": (HUB, FLOW, 2.6)}[kind]
    cls = ' class="mono"' if mono else ""
    wgt = 600 if mono else 800
    s = f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>'
    if sub:
        s += f'<text{cls} x="{x+w/2}" y="{y+h/2-2}" text-anchor="middle" font-size="{fs}" font-weight="{wgt}">{title}</text>'
        s += f'<text x="{x+w/2}" y="{y+h/2+19}" text-anchor="middle" font-size="14" style="fill:{MUTED}">{sub}</text>'
    else:
        s += f'<text{cls} x="{x+w/2}" y="{y+h/2+fs*0.35}" text-anchor="middle" font-size="{fs}" font-weight="{wgt}">{title}</text>'
    return s


def line(d, color=FLOW, w=2, dash=None, marker=None, extra=""):
    m = f' marker-end="url(#{marker})"' if marker else ""
    da = f' stroke-dasharray="{dash}"' if dash else ""
    return f'<path d="{d}" stroke="{color}" stroke-width="{w}" fill="none"{da}{m} {extra}/>'


def xmark(x, y, r=10, color=CORAL, bg=True):
    s = f'<rect x="{x-r-3}" y="{y-r-3}" width="{2*r+6}" height="{2*r+6}" fill="{GROUND}"/>' if bg else ""
    return s + f'<g stroke="{color}" stroke-width="4" stroke-linecap="round"><path d="M{x-r},{y-r} L{x+r},{y+r} M{x+r},{y-r} L{x-r},{y+r}"/></g>'


def save(name, h, title, sub, body, dy=0, ts=46):
    if dy:
        body = f'<g transform="translate(0,{dy})">{body}</g>'
        h += dy
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="{h}" viewBox="0 0 800 {h}">{STYLE}{DEFS}'
           f'<rect width="800" height="{h}" fill="{GROUND}"/><rect width="800" height="{h}" fill="url(#dots)"/>'
           f'<text class="title" x="40" y="68" style="font-size:{ts}px">{title}</text><text class="sub" x="40" y="98">{sub}</text>{body}</svg>')
    open(f"{OUT}/{name}.svg", "w").write(svg)
    open(f"{OUT}/{name}.h", "w").write(str(h))


# ------------------------------------------------------------------ 1 overview
b = ""
b += f'<text class="mono cap" x="40" y="156">POST /payments</text>'
b += line("M130,200 H190", marker="ar")
b += box(40, 172, 90, 56, "Shop", fs=20)
b += f'<rect x="190" y="136" width="300" height="236" rx="16" fill="{HUB}" stroke="{FLOW}" stroke-width="2.4"/>'
b += '<text x="212" y="172" font-size="22" font-weight="800">Conduit</text>'
mods = ["idempotency", "state machine", "router + breaker", "ledger", "outbox + webhooks", "reconciliation"]
for i, m in enumerate(mods):
    x, y = 212 + (i % 2) * 138, 190 + (i // 2) * 58
    b += f'<rect x="{x}" y="{y}" width="128" height="44" rx="9" fill="{GROUND}" stroke="{LINE}" stroke-width="1.6"/>'
    b += f'<text class="mono" x="{x+64}" y="{y+27}" text-anchor="middle" font-size="{12 if len(m) > 14 else 13}" style="fill:{FLOW}">{m}</text>'
b += line("M490,204 H520 Q540,204 540,184 V168 Q540,148 560,148 H574", marker="ar")
b += line("M490,254 H574", marker="ar")
b += line("M490,304 H520 Q540,304 540,324 V340 Q540,360 560,360 H574", color=LINE, dash="7 7", marker="arm")
for i, (n, s_, k) in enumerate([("Stripe", "USD, test mode", "plain"), ("Razorpay", "INR, test mode", "plain"), ("Mock", "for tests and failover", "dim")]):
    y = 118 + i * 106
    b += box(580, y, 180, 60, n, s_, kind=k, fs=20)
# numbers
stats = [("400+", "automatic tests"), ("0", "double charges in 3,000 repeated requests"), ("100%", "of payments succeeded with the provider down")]
for i, (n, t) in enumerate(stats):
    x = 40 + i * 245
    b += f'<text x="{x}" y="446" font-size="34" font-weight="800" style="fill:{FLOW}">{n}</text>'
    words = t.split(" ")
    l1, l2 = " ".join(words[:3]), " ".join(words[3:])
    b += f'<text class="cap" x="{x}" y="470">{l1}</text><text class="cap" x="{x}" y="490">{l2}</text>'
save("overview", 520, "One API in front of every provider",
     "Your shop talks to Conduit. Conduit talks to the providers and keeps its own record.", b)

# ------------------------------------------------------------------ 2 payment life
b = ""
cols = [40, 230, 420, 610]
for x, nm in zip(cols, ["created", "authorized", "captured", "refunded"]):
    b += box(x, 170, 150, 56, nm, kind="hub" if nm == "captured" else "plain", fs=18, mono=True)
b += line("M190,198 H226", marker="ar") + line("M380,198 H416", marker="ar") + line("M570,198 H606", marker="ar")
b += box(520, 270, 200, 52, "partially_refunded", fs=15, mono=True)
b += line("M495,226 V296 H516", marker="ar") + line("M720,296 H735 V230", marker="ar")
b += box(140, 58 + 8, 230, 46, "failed  or  canceled", kind="dim", fs=15, mono=True)
b += line("M115,170 V100 Q115,89 126,89 H140", color=LINE, marker="arm") + line("M305,170 V114", color=LINE, marker="arm")
b += line("M305,226 V362 Q305,378 321,378 H730 Q746,378 746,362 V230", color=CORAL, dash="8 8", marker="arc")
b += xmark(520, 378)
b += f'<text class="mono" x="520" y="414" text-anchor="middle" font-size="15" style="fill:{CORAL}">refund before capture: rejected</text>'
b += f'<text class="cap" x="40" y="452">Seven statuses. state_machine.py is the only file that decides which moves are legal.</text>'
save("payment-life", 480, "A payment cannot skip a step",
     "Every status change goes through one gatekeeper.", b, dy=50)

# ------------------------------------------------------------------ 3 idempotency
b = f'<text class="mono cap" x="40" y="132">Idempotency-Key: k-42</text>'
for i in range(10):
    y = 150 + i * 20
    b += f'<path d="M40,{y} H170 Q230,{y} 300,238" stroke="{FLOW}" stroke-opacity="{.95 if i == 0 else .5}" stroke-width="{2.4 if i == 0 else 1.6}" fill="none"/>'
b += f'<text class="mono cap" x="40" y="378">10 identical requests</text>'
b += box(300, 198, 200, 80, "Conduit", "same key, same answer", kind="hub", fs=22)
b += line("M500,238 H600", w=3.4, marker="ar") + '<circle cx="550" cy="238" r="6" fill="#fff"/>'
b += box(604, 198, 156, 80, "1 payment", "charged once", kind="good", fs=20)
b += f'<text x="40" y="430" font-size="17" style="fill:{MUTED}">Test: <tspan class="b" style="fill:#fff">300</tspan> keys, each sent <tspan class="b" style="fill:#fff">10</tspan> times at once (3,000 requests). Result: <tspan class="b" style="fill:{FLOW}">300</tspan> payments, <tspan class="b" style="fill:{FLOW}">0</tspan> duplicates.</text>'
save("idempotency", 460, "Send it ten times, charged once",
     "A retry or a double-click sends the same request again. Conduit returns the first answer.", b)

# ------------------------------------------------------------------ 4 breaker
b = ""
b += box(40, 150, 190, 84, "closed", "calls go through", kind="good", fs=24, mono=True)
b += box(305, 150, 190, 84, "open", "no calls for 30 s", kind="bad", fs=24, mono=True)
b += box(570, 150, 190, 84, "half-open", "one test call", kind="dim", fs=22, mono=True)
b += line("M230,192 H301", color=CORAL, marker="arc") + line("M495,192 H566", color="#5E9A8A", marker="arm")
b += f'<text x="265" y="176" text-anchor="middle" font-size="14" style="fill:{CORAL}">too many</text><text x="265" y="216" text-anchor="middle" font-size="14" style="fill:{CORAL}">failures</text>'
b += f'<text x="530" y="176" text-anchor="middle" font-size="14" style="fill:{MUTED}">cooldown</text><text x="530" y="216" text-anchor="middle" font-size="14" style="fill:{MUTED}">is over</text>'
b += line("M665,234 V290 Q665,306 649,306 H151 Q135,306 135,290 V238", marker="ar")
b += f'<text x="400" y="332" text-anchor="middle" font-size="16" style="fill:{FLOW}">test call works: the breaker closes</text>'
b += line("M665,150 V122 Q665,110 653,110 H412 Q400,110 400,122 V146", color=CORAL, dash="8 8", marker="arc")
b += f'<text x="532" y="102" text-anchor="middle" font-size="16" style="fill:{CORAL}">test call fails: open again</text>'
b += f'<text x="40" y="376" font-size="15" style="fill:{MUTED}">A call that times out (3 s) or takes longer than 1 s counts against the provider.</text>'
b += f'<text x="40" y="398" font-size="15" style="fill:{MUTED}">A card the bank declines does not: that is a normal answer.</text>'
b += f'<text x="40" y="430" font-size="17" style="fill:{MUTED}">Server down, benchmark: <tspan class="b" style="fill:{FLOW}">100%</tspan> of 2,252 payments still succeeded on the next provider.</text>'
save("circuit-breaker", 450, "When a provider fails, traffic moves on",
     "Health and breaker state live in Redis, so every API process agrees.", b, dy=40, ts=40)

# ------------------------------------------------------------------ 5 ledger
b = f'<text x="40" y="146" font-size="20" font-weight="800">One captured payment of $347.00</text>'
b += f'<text class="mono cap" x="40" y="184">debit</text>'
b += f'<rect x="40" y="194" width="720" height="58" rx="11" fill="{HUB}" stroke="{FLOW}" stroke-width="2.2"/>'
b += '<text class="mono" x="60" y="230" font-size="16">provider_clearing</text><text x="740" y="231" text-anchor="end" font-size="22" font-weight="800">$347.00</text>'
b += f'<text class="mono cap" x="40" y="294">credit</text>'
w1 = round(720 * 340.06 / 347)
b += f'<rect x="40" y="304" width="{w1-4}" height="58" rx="11" fill="{HUB}" stroke="{FLOW}" stroke-width="2.2"/>'
b += f'<text class="mono" x="60" y="340" font-size="16">merchant_balance</text><text x="{40+w1-22}" y="341" text-anchor="end" font-size="22" font-weight="800">$340.06</text>'
b += f'<rect x="{40+w1}" y="304" width="{720-w1}" height="58" rx="8" fill="{GROUND}" stroke="{CORAL}" stroke-width="2.2"/>'
b += line(f"M{40+w1+(720-w1)/2},362 V386", color=CORAL, w=1.6)
b += f'<text x="760" y="410" text-anchor="end" font-size="17" style="fill:{CORAL}"><tspan class="mono" font-size="14">provider_fees </tspan><tspan class="b">$6.94</tspan></text>'
b += line("M400,252 V298", dash="2 8", w=2.2, extra='stroke-linecap="round"')
b += f'<text class="mono" x="412" y="280" font-size="18" style="fill:{FLOW}">=</text>'
b += f'<text x="40" y="446" font-size="15" style="fill:{MUTED}">The fee is an example rate of 200 basis points (2%).</text>'
b += f'<text x="40" y="470" font-size="15" style="fill:{MUTED}">Under load: <tspan class="b" style="fill:#fff">6,002</tspan> ledger transactions, <tspan class="b" style="fill:{FLOW}">0</tspan> with debits different from credits.</text>'
save("ledger", 500, "Every cent is accounted for",
     "Each capture posts to a double-entry ledger. Debits always equal credits.", b)

# ------------------------------------------------------------------ 6 safety nets
def lane(y, title, desc, steps):
    s = f'<text x="40" y="{y}" font-size="19" font-weight="800">{title}</text>'
    s += f'<text class="cap" x="40" y="{y+22}">{desc}</text>'
    for i, (t, k) in enumerate(steps):
        x = 40 + i * 265
        s += box(x, y + 36, 210, 52, t, kind=k, fs=15, mono=True)
        if i < 2:
            s += line(f"M{x+212},{y+62} H{x+261}", marker="ar")
    return s
b = ""
b += lane(140, "Outbox", "Saved in the same commit as the payment. Delivery is at-least-once.", [("payment saved", "plain"), ("outbox row", "hub"), ("Redis stream", "plain")])
b += lane(288, "Webhooks", "Signature checked. Retried after 2s, 4s, 8s, up to 5 minutes, then kept for a person.", [("signature check", "plain"), ("retry with backoff", "hub"), ("dead letter", "bad")])
b += lane(436, "Reconciliation", "Compares the provider's report with our books. 8 kinds of finding. Never fixes anything itself.", [("provider records", "plain"), ("Conduit records", "hub"), ("findings", "bad")])
save("safety-nets", 600, "Events are kept, books are checked",
     "Three nets for the moments when something fails halfway.", b)

# ------------------------------------------------------------------ 7 benchmark
b = f'<text x="40" y="140" font-size="18" font-weight="800">The rig (all on one laptop)</text>'
chain = [("k6", "load"), ("Conduit", "API"), ("Toxiproxy", "breaks things"), ("fake Stripe", "25 ms a call")]
for i, (t, s_) in enumerate(chain):
    x = 40 + i * 190
    b += box(x, 156, 150, 60, t, s_, kind="hub" if t == "Conduit" else "plain", fs=18)
    if i < 3:
        b += line(f"M{x+152},186 H{x+186}", marker="ar")
b += box(190, 250, 150, 44, "Postgres", kind="dim", fs=16) + box(380, 250, 150, 44, "Redis", kind="dim", fs=16)
b += line("M265,216 V250", color=LINE, marker="arm") + line("M330,216 L430,250", color=LINE, marker="arm")
# capacity chart
b += f'<text x="40" y="346" font-size="18" font-weight="800">Payments per second: asked for, and done</text>'
asked = [50, 100, 200, 300, 400, 600]
one = [50, 99.9, 199.8, 265.9, 241.0, 235.8]
four = [50, 99.9, 199.8, 297.6, 356.1, 484.9]
X0, X1, Y0, Y1 = 90, 760, 590, 372
px = lambda a: X0 + (a - 50) / 550 * (X1 - X0)
py = lambda v: Y0 - v / 650 * (Y0 - Y1)
for v in (0, 200, 400, 600):
    b += f'<path d="M{X0},{py(v)} H{X1}" stroke="{FLOW}" stroke-opacity=".14"/><text class="mono cap" x="{X0-10}" y="{py(v)+5}" text-anchor="end" font-size="13">{v}</text>'
b += f'<path d="M{px(50)},{py(50)} L{px(600)},{py(600)}" stroke="{MUTED}" stroke-opacity=".6" stroke-width="1.6" stroke-dasharray="2 7" stroke-linecap="round"/>'
b += "<path d='M" + " L".join(f"{px(a)},{py(v)}" for a, v in zip(asked, one)) + f"' stroke='{CORAL}' stroke-width='3' fill='none' stroke-linejoin='round'/>"
b += "<path d='M" + " L".join(f"{px(a)},{py(v)}" for a, v in zip(asked, four)) + f"' stroke='{FLOW}' stroke-width='3.6' fill='none' stroke-linejoin='round'/>"
for a, v in zip(asked, one): b += f'<circle cx="{px(a)}" cy="{py(v)}" r="4.5" fill="{CORAL}"/>'
for a, v in zip(asked, four): b += f'<circle cx="{px(a)}" cy="{py(v)}" r="5" fill="{FLOW}"/>'
for a in asked: b += f'<text class="mono cap" x="{px(a)}" y="{Y0+24}" text-anchor="middle" font-size="13">{a}</text>'
b += f'<text x="{px(600)-10}" y="{py(484.9)-14}" text-anchor="end" font-size="15" font-weight="800" style="fill:{FLOW}">4 workers: 485/s</text>'
b += f'<text x="{px(600)-10}" y="{py(235.8)+28}" text-anchor="end" font-size="15" font-weight="800" style="fill:{CORAL}">1 worker: 236/s</text>'
b += f'<text class="cap" x="{(X0+X1)/2}" y="{Y0+46}" text-anchor="middle">asked for per second</text>'
b += f'<text class="cap" x="40" y="{Y0+78}">Up to 200/s on one worker: p95 37 ms. Past the limit the answers stay right but wait in line.</text>'
# fault bars
y0 = 710
b += f'<text x="40" y="{y0}" font-size="18" font-weight="800">Payments that succeeded while the provider was broken</text>'
rows = [("refuses connections", 100.0, FLOW), ("cuts every connection", 100.0, FLOW), ("1.5 s slower", 100.0, FLOW), ("never answers", 93.4, CORAL)]
for i, (t, v, c) in enumerate(rows):
    y = y0 + 22 + i * 40
    b += f'<text class="cap" x="40" y="{y+20}" font-size="15">{t}</text>'
    b += f'<rect x="230" y="{y+4}" width="470" height="22" rx="6" fill="none" stroke="{LINE}" stroke-width="1.5"/><rect x="230" y="{y+4}" width="{470*v/100}" height="22" rx="6" fill="{c}" fill-opacity=".85"/>'
    b += f'<text x="712" y="{y+21}" font-size="16" font-weight="800">{v:g}%</text>'
b += f'<text class="cap" x="40" y="{y0+196}">Test mode, one laptop, a fake provider with a 25 ms delay.</text>'
b += f'<text class="cap" x="40" y="{y0+216}">The numbers describe Conduit, not real Stripe or Razorpay.</text>'
save("benchmarks", 970, "I pushed it until it queued", "Load, then faults, with the database and the provider's own count checked afterwards.", b)

# ------------------------------------------------------------------ 8 bug
b = f'<text x="40" y="146" font-size="19" font-weight="800">The connection pool: 15</text>'
for i in range(15):
    cx, cy = 66 + (i % 5) * 52, 190 + (i // 5) * 52
    b += f'<circle cx="{cx}" cy="{cy}" r="19" fill="{GROUND}" stroke="{CORAL}" stroke-width="2.6"/><circle cx="{cx}" cy="{cy}" r="7" fill="{CORAL}"/>'
b += f'<text class="mono" x="40" y="356" font-size="14" style="fill:{CORAL}">all 15 waiting on</text><text class="mono" x="40" y="376" font-size="14" style="fill:{CORAL}">one silent provider</text>'
b += f'<text x="340" y="146" font-size="19" font-weight="800">After the first fix</text>'
rows = [("Provider answers 1.5 s slower", "typical wait", "16.7 s", "12 ms"), ("Provider never answers", "payments that succeeded", "20.5%", "93.4%")]
for i, (t, lab, a_, c_) in enumerate(rows):
    y = 164 + i * 112
    b += f'<rect x="340" y="{y}" width="420" height="96" rx="12" fill="{GROUND}" stroke="{LINE}" stroke-width="1.8"/>'
    b += f'<text x="360" y="{y+28}" font-size="16" font-weight="800">{t}</text><text class="cap" x="360" y="{y+48}">{lab}</text>'
    b += f'<text x="360" y="{y+82}" font-size="32" font-weight="800" style="fill:{CORAL}">{a_}</text>'
    b += line(f"M{360+len(a_)*20+14},{y+70} h40", marker="ar")
    b += f'<text x="{360+len(a_)*20+68}" y="{y+82}" font-size="32" font-weight="800" style="fill:{FLOW}">{c_}</text>'
b += f'<text x="40" y="424" font-size="15" style="fill:{MUTED}">Why: Conduit holds a database connection while it waits for the provider.</text>'
b += f'<text x="40" y="446" font-size="15" style="fill:{MUTED}">The pool has only 15. First fix: calls time out, and slow calls count as failing.</text>'
b += f'<text x="40" y="468" font-size="15" style="fill:{MUTED}">Still to do: call the provider outside the database transaction.</text>'
save("the-bug", 500, "The bug I found by breaking it", "Found by the fault tests, then improved. Better, not finished.", b)
print("svgs written")
