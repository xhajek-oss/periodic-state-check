import asyncio
import json
import os
import time
from collections import Counter
from playwright.async_api import async_playwright

async def main():
    start = time.monotonic()
    config = json.loads(os.environ["MONITOR_CONFIG"])
    counts = Counter()
    pending = []
    network = Counter()
    endpoint_ids = {}
    hall_reads = set()
    hall_headers = {}
    phase = "landing"
    async def inspect(response):
        try:
            counts["responses"] += 1
            from urllib.parse import urlsplit
            req = response.request
            if req.resource_type in ("xhr", "fetch"):
                u = urlsplit(response.url)
                key = (u.netloc, u.path)
                idx = endpoint_ids.setdefault(key, len(endpoint_ids)+1)
                mime = response.headers.get("content-type", "").lower()
                kind = "json" if "json" in mime else "html" if "html" in mime else "other"
                network[(phase, idx, req.method, response.status, kind)] += 1
                if req.method == "GET" and response.status == 200:
                    try:
                        body = await response.body()
                        if len(body) <= 2000000:
                            import re
                            raw = body.decode("utf-8", errors="replace")
                            hints = [int(bool(re.search(p, raw, re.I))) for p in ("seat|sedadl", "row|řad", "available|occupied|free|reserved", "event|performance|termín")]
                            if phase == "hall" and all(hints[:3]) and u.netloc == urlsplit(config["sample_url"]).netloc:
                                hall_reads.add(response.url)
                                hall_headers[response.url] = await req.all_headers()
                            print(f"endpoint_body={idx} bytes={len(body)} seat_hint={hints[0]} row_hint={hints[1]} status_hint={hints[2]} event_hint={hints[3]}")
                    except Exception:
                        counts["body_errors"] += 1
            if "json" not in response.headers.get("content-type", "").lower():
                return
            counts["json_responses"] += 1
            if int(response.headers.get("content-length", "0")) > 2000000:
                return
            data = await response.json()
            stack = [data]
            keys = set()
            while stack and len(keys) < 1000:
                node = stack.pop()
                if isinstance(node, dict):
                    keys.update(str(k).lower() for k in node)
                    stack.extend(node.values())
                elif isinstance(node, list):
                    stack.extend(node[:1000])
            if any("seat" in k for k in keys):
                counts["seat_key_responses"] += 1
            if any("row" in k for k in keys):
                counts["row_key_responses"] += 1
            if any("availab" in k or "occup" in k for k in keys):
                counts["availability_key_responses"] += 1
        except Exception:
            counts["inspection_errors"] += 1
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Network.enable")
        initiators = {}
        def capture(event):
            if event.get("type") in ("XHR","Fetch"):
                init = event.get("initiator",{})
                frames = init.get("stack",{}).get("callFrames",[])
                initiators[event["request"]["url"]] = (init.get("type","unknown"), len(frames), sum(bool(f.get("url")) for f in frames))
        cdp.on("Network.requestWillBeSent", capture)
        dom_attrs = {}
        seat_map = {}
        def on_response(response):
            pending.append(asyncio.create_task(inspect(response)))
        page.on("response", on_response)
        from urllib.parse import urlsplit
        from probe import fetch
        from urllib.parse import urljoin
        program, base, _, _ = await asyncio.to_thread(fetch, config["target_url"])
        groups = {}
        for href, label in program.links:
            u = urlsplit(urljoin(base, href))
            parts = u.path.strip("/").split("/")
            if u.scheme == "https" and u.netloc == urlsplit(base).netloc and not u.query and not u.fragment and len(parts)>1 and label.strip():
                groups.setdefault(tuple(parts[:-1]), set()).add(u.geturl())
        sample = urlsplit(config["sample_url"])
        import re
        targets = set()
        if groups:
            for url in sorted(max(groups.values(), key=len))[:40]:
                detail, detail_base, _, _ = await asyncio.to_thread(fetch, url)
                if not any(re.search(r"\b"+re.escape(w)+r"\b", " ".join(detail.parts), re.I) for w in config["keywords"]):
                    continue
                values = [h for h,_ in detail.links] + detail.embed_urls
                values += [v for a in detail.control_attrs + detail.forms for v in a.values() if isinstance(v,str)]
                for v in values:
                    u = urlsplit(urljoin(detail_base,v))
                    if u.scheme == "https" and u.netloc == sample.netloc:
                        targets.add(u.geturl())
        print(f"landing_targets={len(targets)}")
        for landing in sorted(targets)[:3]:
            response = await page.goto(landing, wait_until="domcontentloaded", timeout=25000)
            await page.wait_for_timeout(3000)
            links = await page.locator("a[href]").evaluate_all("(nodes)=>nodes.map(e=>e.href)")
            hall_prefix = sample.path.strip("/").split("/")[:3]
            hall_links = {u for u in links if urlsplit(u).netloc == sample.netloc and urlsplit(u).path.strip("/").split("/")[:3] == hall_prefix}
            print(f"landing_status={response.status if response else 0} rendered_links={len(links)} hall_links={len(hall_links)}")
            for frame in page.frames:
                try:
                    info = await frame.evaluate("""() => ({
                        links: [...document.querySelectorAll('a[href]')].map(e=>e.href),
                        forms: [...document.forms].map(f=>({method:f.method, action:f.action, fields:f.elements.length})),
                        controls: document.querySelectorAll('button,input,select').length,
                        date_nodes: [...document.querySelectorAll('time,[datetime]')].length,
                        event_attributes: [...document.querySelectorAll('*')].filter(e=>[...e.attributes].some(a=>/event|performance|term|date|show/i.test(a.name))).length
                    })""")
                    urls = [urlsplit(u) for u in info["links"]]
                    same = [u for u in urls if u.netloc == sample.netloc]
                    print(f"landing_frame links={len(urls)} booking_links={len(same)} numeric_paths={sum(any(p.isdecimal() for p in u.path.split('/')) for u in same)} hall_paths={sum(u.path.strip('/').split('/')[:3]==hall_prefix for u in same)} forms={len(info['forms'])} get_forms={sum(f['method']=='get' for f in info['forms'])} controls={info['controls']} date_nodes={info['date_nodes']} event_attributes={info['event_attributes']}")
                except Exception:
                    print("landing_frame_failed")
            print(f"landing_controls={await page.locator('button,input').count()} landing_frames={len(page.frames)}")
        # Discover current read-only navigation targets on the rendered program.
        phase = "program_navigation"
        await page.goto(config["target_url"], wait_until="domcontentloaded", timeout=25000)
        await page.wait_for_timeout(2000)
        candidates = {}
        for frame in page.frames:
            entries = await frame.evaluate("""() => [...document.querySelectorAll('a[href]')].map(e=>({url:e.href,label:(e.innerText+' '+(e.title||'')+' '+(e.getAttribute('aria-label')||'')).trim()}))""")
            for entry in entries:
                u = urlsplit(entry["url"])
                if u.scheme == "https" and u.netloc == sample.netloc:
                    candidates[u.geturl()] = entry["label"]
        prefix = sample.path.strip("/").split("/")[:3]
        direct = [u for u in candidates if urlsplit(u).path.strip("/").split("/")[:3] == prefix]
        print(f"program_booking_links={len(candidates)} program_hall_links={len(direct)}")
        # Inspect candidate detail pages in a browser, not just static HTML.
        if not direct and groups:
            for detail_url in sorted(max(groups.values(),key=len))[:30]:
                try:
                    await page.goto(detail_url,wait_until="domcontentloaded",timeout=12000)
                    body = await page.locator("body").inner_text(timeout=3000)
                    if not any(re.search(r"\b"+re.escape(w)+r"\b",body,re.I) for w in config["keywords"]):
                        continue
                    for frame in page.frames:
                        links = await frame.locator("a[href]").evaluate_all("(nodes)=>nodes.map(e=>e.href)")
                        for link in links:
                            u = urlsplit(link)
                            if u.scheme=="https" and u.netloc==sample.netloc and u.path.strip("/").split("/")[:3]==prefix:
                                direct.append(u.geturl())
                    if direct:
                        break
                except Exception:
                    counts["navigation_errors"] += 1
        direct = list(dict.fromkeys(direct))
        print(f"current_hall_candidates={len(direct)}")
        phase = "hall"
        target = direct[0] if direct else config["sample_url"]
        print(f"using_discovered_target={int(bool(direct))}")
        if urlsplit(target).scheme != "https":
            raise ValueError()
        import re
        try:
            raw, _, status, seconds = await asyncio.to_thread(fetch, target)
            print(f"http_status={status} http_seconds={seconds:.2f}")
            print(f"http_scripts={raw.scripts} http_controls={raw.controls}")
            print(f"http_class_attributes={sum(a == 'class' for a in raw.attrs)}")
            print(f"http_seat_hints={sum(bool(re.search(r'seat|sedadl|hledi|availability', x, re.I)) for x in raw.parts)}")
        except Exception:
            print("http_sample_failed")
        response = await page.goto(target, wait_until="domcontentloaded", timeout=25000)
        await page.wait_for_timeout(5000)
        print(f"browser_status={response.status if response else 0} frames={len(page.frames)}")
        for frame in page.frames:
            stats = await frame.evaluate("""() => {
                const all = Array.from(document.querySelectorAll('*'));
                const text = document.body?.innerText || '';
                const hints = /seat|sedadl|hledi|availability|occupied|free|reserved/i;
                const globals = Object.keys(window).filter(k => hints.test(k));
                return {
                    elements: all.length,
                    svg: document.querySelectorAll('svg').length,
                    svg_shapes: document.querySelectorAll('svg circle,svg rect,svg path,svg use').length,
                    canvas: document.querySelectorAll('canvas').length,
                    images: document.images.length,
                    class_hints: all.filter(e => hints.test(e.getAttribute('class') || '')).length,
                    attribute_hints: all.filter(e => Array.from(e.attributes).some(a => hints.test(a.name))).length,
                    global_hints: globals.length,
                    row_text: Number(/\\b(row|řada|řady)\\b/i.test(text)),
                    seat_text: Number(/seat|sedadl|hledi/i.test(text)),
                    error_text: Number(/expired|invalid|not found|chyba|neplatn|vypršel/i.test(text)),
                    login_text: Number(/sign in|log in|přihlásit/i.test(text))
                };
            }""")
            print("rendered_stats=" + json.dumps(stats, sort_keys=True))
            structure = await frame.evaluate("""() => {
                const hints = /seat|sedadl|hledi|availability|occupied|free|reserved/i;
                const nodes = Array.from(document.querySelectorAll('[class]')).filter(e => hints.test(e.className?.baseVal || e.getAttribute('class') || ''));
                const groups = new Map();
                for (const e of nodes) {
                    const key = e.tagName + '|' + e.getAttribute('class');
                    if (!groups.has(key)) groups.set(key, []);
                    groups.get(key).push(e);
                }
                return Array.from(groups.values()).sort((a,b)=>b.length-a.length).slice(0,15).map(g => ({
                    count:g.length,
                    leaf:g.filter(e=>!e.children.length).length,
                    titled:g.filter(e=>e.hasAttribute('title')).length,
                    identified:g.filter(e=>e.id).length,
                    numeric_text:g.filter(e=>/^\\s*\\d+\\s*$/.test(e.textContent)).length,
                    data_attributes:g.filter(e=>Array.from(e.attributes).some(a=>a.name.startsWith('data-'))).length,
                    free_hint:Number(/free|available|voln/i.test(g[0].getAttribute('class'))),
                    occupied_hint:Number(/occupied|reserved|sold|obsazen|prodan/i.test(g[0].getAttribute('class'))),
                    row_hint:Number(/row|rada/i.test(g[0].getAttribute('class')))
                }));
            }""")
            seats = await frame.evaluate("""() => {
                const nodes = Array.from(document.querySelectorAll('[id][title][class]')).filter(e =>
                    !e.children.length && /free|available|voln/i.test(e.getAttribute('class')) &&
                    !/occupied|reserved|sold|obsazen|prodan|unavailable/i.test(e.getAttribute('class')));
                return nodes.map(e => ({
                    id:e.id, title:e.title,
                    attrs:Array.from(e.attributes).filter(a=>a.name.startsWith('data-')).map(a=>({name:a.name,value:a.value})),
                    parents:[e.parentElement,e.parentElement?.parentElement].filter(Boolean).map(p=>({id:p.id, title:p.title, numeric:/^\\s*\\d+\\s*$/.test(p.textContent)}))
                }));
            }""")
            dom_attrs.update({s["id"]:{a["name"]:a["value"] for a in s["attrs"]} for s in seats})
            shapes = Counter()
            fields = {}
            for seat in seats:
                title = seat["title"]
                shape = re.sub(r"\d+", "0", title)
                shape = re.sub(r"[^\W\d_]+", "W", shape)
                shape = re.sub(r"[^0W\s:;,./()|+-]", "?", shape)
                shapes[shape[:120]] += 1
                for a in seat["attrs"]:
                    fields.setdefault(a["name"], []).append(a["value"])
            for i, (shape, count) in enumerate(shapes.most_common(8), 1):
                print(f"title_shape={i} count={count} pattern={json.dumps(shape)}")
            for i, values in enumerate(fields.values(), 1):
                print(f"data_field={i} present={len(values)} distinct={len(set(values))} numeric={sum(v.isdecimal() for v in values)} json_like={sum(v.startswith(('{','[')) for v in values)}")
            print(f"parent_ids={sum(any(p['id'] for p in s['parents']) for s in seats)} parent_titles={sum(any(p['title'] for p in s['parents']) for s in seats)}")
            from html import unescape
            from html.parser import HTMLParser
            class LabelText(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.parts = []
                def handle_data(self, data):
                    self.parts.append(data)
            for i, values in enumerate(fields.values(), 1):
                if len(set(values)) < 2:
                    continue
                shapes = Counter()
                row_hits = seat_hits = 0
                for value in values:
                    value = unescape(value)
                    parser = LabelText()
                    parser.feed(value)
                    plain = " ".join(parser.parts)
                    row_hits += int(bool(re.search(r"řad|row", plain, re.I)))
                    seat_hits += int(bool(re.search(r"sedadl|místo|seat", plain, re.I)))
                    shape = re.sub(r"\d+", "0", plain)
                    shape = re.sub(r"[^\W\d_]+", "W", shape)
                    shape = re.sub(r"[^0W\s:;,./()|+-]", "?", shape)
                    shapes[shape[:120]] += 1
                print(f"field_detail={i} row_hints={row_hits} seat_hints={seat_hits}")
                for shape, count in shapes.most_common(3):
                    print(f"field_shape={i} count={count} pattern={json.dumps(shape)}")
            globals_stats = await frame.evaluate("""() => {
                const hints = /seat|sedadl|hledi|availability|occupied|free|reserved/i;
                return Object.keys(window).filter(k=>hints.test(k)).slice(0,30).map(k=>{
                    const d = Object.getOwnPropertyDescriptor(window,k);
                    const v = d && 'value' in d ? d.value : undefined;
                    const sample = Array.isArray(v) ? v.slice(0,20) : [v];
                    const keys = new Set();
                    for (const x of sample) if(x && typeof x==='object') for(const a of Object.keys(x).slice(0,100)) keys.add(a);
                    return {kind:Array.isArray(v)?'array':typeof v, size:Array.isArray(v)?v.length:keys.size,
                        row_keys:[...keys].filter(k=>/row|rada|řad/i.test(k)).length,
                        seat_keys:[...keys].filter(k=>/seat|sedadl|place/i.test(k)).length};
                });
            }""")
            for i, item in enumerate(globals_stats, 1):
                print(f"global_group={i} " + json.dumps(item, sort_keys=True))
            rows = Counter()
            pairs = set()
            sectors = Counter()
            ground_rows = Counter()
            ground_pairs = set()
            parsed = 0
            for seat in seats:
                labels = []
                for a in seat["attrs"]:
                    parser = LabelText()
                    parser.feed(unescape(a["value"]))
                    labels.append(" ".join(parser.parts))
                title = " ".join(labels)
                row = re.search(r"(?:řad[ayěu]?|row)\s*[:.\-]?\s*(\d+)", title, re.I)
                number = re.search(r"(?:sedadlo|sedadla|místo|seat)\s*[:.\-]?\s*(\d+)", title, re.I)
                sector = "unknown"
                if re.search(r"balk[oó]n|balcony|l[oó]ž|box|přístav", title, re.I):
                    sector = "excluded"
                elif re.search(r"přízemí|prizemi|stalls|ground floor", title, re.I):
                    sector = "ground"
                sectors[sector] += 1
                if row and number and sector != "unknown":
                    seat_map[seat["id"]] = (sector, int(row.group(1)), int(number.group(1)))
                if row:
                    n = int(row.group(1))
                    rows[n] += 1
                    if number:
                        parsed += 1
                        pairs.add((n, int(number.group(1))))
                        if sector == "ground":
                            ground_rows[n] += 1
                            ground_pairs.add((n, int(number.group(1))))
            limit = int(config.get("seats", {}).get("max_row", 5))
            print(f"free_candidates={len(seats)} unique_ids={len({s['id'] for s in seats})} parsed_rows={sum(rows.values())} parsed_seat_pairs={parsed}")
            print(f"front_row_candidates={sum(v for k,v in rows.items() if 1 <= k <= limit)} adjacent_number_pairs={sum(1 for r,n in pairs if 1 <= r <= limit and (r,n+1) in pairs)}")
            print("sector_counts=" + json.dumps(sectors, sort_keys=True))
            print("ground_front_row_counts=" + json.dumps({r:ground_rows[r] for r in range(1,limit+1)}))
            print(f"ground_front_candidates={sum(v for k,v in ground_rows.items() if 1 <= k <= limit)}")
            print("front_row_counts=" + json.dumps({r:rows[r] for r in range(1,limit+1)}))
            for i, group in enumerate(structure, 1):
                print(f"element_group={i} " + json.dumps(group, sort_keys=True))
        page.remove_listener("response", on_response)
        if pending:
            _, unfinished = await asyncio.wait(pending, timeout=5)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        # Replay only observed same-origin GET URLs, without browser cookies.
        for i, url in enumerate(sorted(hall_reads)[:3], 1):
            try:
                import urllib.request
                from html.parser import HTMLParser
                from html import unescape
                class Seats(HTMLParser):
                    def __init__(self):
                        super().__init__()
                        self.ids = set()
                        self.ground = set()
                        self.front = set()
                        self.compare = Counter()
                    def handle_starttag(self, tag, attrs):
                        a = dict(attrs)
                        cls = a.get("class") or ""
                        ident = a.get("id")
                        if not ident or not re.search(r"free|available|voln", cls, re.I) or re.search(r"occupied|reserved|sold|obsazen|prodan|unavailable", cls, re.I):
                            return
                        self.ids.add(ident)
                        raw_attrs = {k:v or "" for k,v in attrs if k.startswith("data-")}
                        if ident in dom_attrs:
                            self.compare["matched_ids"] += 1
                            for k,v in dom_attrs[ident].items():
                                self.compare["dom_fields"] += 1
                                if k in raw_attrs:
                                    self.compare["shared_fields"] += 1
                                    self.compare["equal_fields"] += int(raw_attrs[k] == v)
                                if re.search(r"řad|row|přízemí|ground floor", unescape(v), re.I):
                                    self.compare["dom_label_fields"] += 1
                                    self.compare["raw_label_fields"] += int(bool(re.search(r"řad|row|přízemí|ground floor", unescape(raw_attrs.get(k,"")), re.I)))
                            self.compare["raw_fields"] += len(raw_attrs)
                            self.compare["raw_entity_fields"] += sum("&" in v for v in raw_attrs.values())
                        labels = []
                        for k,v in attrs:
                            if k.startswith("data-"):
                                p = LabelText()
                                p.feed(unescape(v or ""))
                                labels.extend(p.parts)
                        label = " ".join(labels)
                        row = re.search(r"(?:řad[ayěu]?|row)\s*[:.\-]?\s*(\d+)", label, re.I)
                        if re.search(r"přízemí|prizemi|stalls|ground floor", label, re.I) and not re.search(r"balk[oó]n|balcony|l[oó]ž|box|přístav", label, re.I):
                            self.ground.add(ident)
                            if row and 1 <= int(row.group(1)) <= int(config.get("seats",{}).get("max_row",5)):
                                self.front.add(ident)
                from http.cookiejar import CookieJar
                headers = {k:v for k,v in hall_headers.get(url,{}).items() if k.lower() in ("user-agent","accept","accept-language","referer","x-requested-with","origin")}
                cookies = await page.context.cookies([url])
                cookie_header = "; ".join(x["name"]+"="+x["value"] for x in cookies)
                class SameOrigin(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):
                        if urlsplit(newurl).scheme != "https" or urlsplit(newurl).netloc != sample.netloc:
                            raise ValueError("redirect")
                        return super().redirect_request(req, fp, code, msg, headers, newurl)
                def replay(mode):
                    t = time.monotonic()
                    h = dict(headers)
                    opener = urllib.request.build_opener(SameOrigin(), urllib.request.HTTPCookieProcessor(CookieJar()))
                    if mode == "browser_session" and cookie_header:
                        h["Cookie"] = cookie_header
                    if mode == "fresh_session":
                        with opener.open(urllib.request.Request(config["sample_url"], headers={k:v for k,v in h.items() if k in ("user-agent","accept-language")}), timeout=12) as initial:
                            raw = initial.read(2000000).decode("utf-8",errors="replace")
                            from urllib.parse import unquote
                            from html import unescape
                            normalized = unescape(unquote(raw)).replace("\\/", "/")
                            path = urlsplit(url).path
                            segments = path.strip("/").split("/")
                            print(f"endpoint_discovery full_path={int(path in normalized)} tail_path={int('/'.join(segments[-2:]) in normalized)} last_segment={int(segments[-1] in normalized)} query_present={int(bool(urlsplit(url).query))}")
                            class Scripts(HTMLParser):
                                def __init__(self):
                                    super().__init__()
                                    self.urls = []
                                def handle_starttag(self, tag, attrs):
                                    if tag == "script":
                                        src = dict(attrs).get("src")
                                        if src:
                                            self.urls.append(urljoin(config["sample_url"],src))
                            scripts = Scripts()
                            scripts.feed(raw)
                            hits = checked = 0
                            for script in dict.fromkeys(scripts.urls):
                                if checked >= 20:
                                    break
                                if urlsplit(script).scheme != "https" or urlsplit(script).netloc != sample.netloc:
                                    continue
                                try:
                                    with opener.open(script, timeout=8) as js:
                                        source = js.read(1000000).decode("utf-8",errors="replace")
                                    checked += 1
                                    hits += int('/'.join(segments[-2:]) in source or path in source)
                                except Exception:
                                    continue
                            print(f"endpoint_scripts_checked={checked} endpoint_scripts_hits={hits}")
                    req = urllib.request.Request(url, headers=h)
                    with opener.open(req, timeout=12) as res:
                        body = res.read(2000001)
                        if len(body)>2000000 or urlsplit(res.geturl()).netloc != sample.netloc:
                            raise ValueError()
                        parser = Seats()
                        parser.feed(body.decode("utf-8",errors="replace"))
                        mapped = parser.ids.intersection(seat_map)
                        ground = {i for i in mapped if seat_map[i][0] == "ground"}
                        front = {i for i in ground if 1 <= seat_map[i][1] <= int(config.get("seats",{}).get("max_row",5))}
                        parser.compare.update({"hybrid_mapped":len(mapped),"hybrid_unknown":len(parser.ids-mapped),"hybrid_ground":len(ground),"hybrid_front":len(front),"hybrid_valid":int(bool(parser.ids) and parser.ids == set(seat_map))})
                        return res.status, len(body), len(parser.ids), len(parser.ground), len(parser.front), time.monotonic()-t, dict(parser.compare)
                for mode in ("headers_only", "browser_session", "fresh_session"):
                    try:
                        status, size, free, ground, front, elapsed, comparison = await asyncio.to_thread(replay, mode)
                        print("attribute_comparison mode="+mode+" "+json.dumps(comparison,sort_keys=True))
                        print(f"direct_replay={i} mode={mode} status={status} bytes={size} free={free} ground={ground} front={front} seconds={elapsed:.2f}")
                    except Exception:
                        print(f"direct_replay={i} mode={mode} failed")
            except Exception:
                print(f"direct_replay={i} failed")
        print(f"hybrid_reference_size={len(seat_map)}")
        # Inspect whether labels are present on non-free seats as well.
        coverage = await page.evaluate("""() => {
            const nodes = [...document.querySelectorAll('[id][class]')].filter(e=>!e.children.length && /occupied|reserved|sold|obsazen|prodan/i.test(e.getAttribute('class')));
            return {occupied:nodes.length, with_data:nodes.filter(e=>[...e.attributes].some(a=>a.name.startsWith('data-'))).length, with_label:nodes.filter(e=>[...e.attributes].some(a=>a.name.startsWith('data-') && /řad|row|přízemí|balcony/i.test(a.value))).length};
        }""")
        print("hybrid_occupied_coverage="+json.dumps(coverage,sort_keys=True))
        for url in sorted(hall_reads):
            kind, depth, sources = initiators.get(url, ("unknown",0,0))
            print(f"endpoint_initiator type={kind} stack_depth={depth} source_frames={sources}")
        print(f"direct_candidates={len(hall_reads)}")
        await browser.close()
    for (stage, idx, method, status, kind), n in sorted(network.items()):
        print(f"network_endpoint={idx} phase={stage} method={method} status={status} kind={kind} count={n}")
    for key in sorted(counts):
        print(f"{key}={counts[key]}")
    print(f"total_seconds={time.monotonic()-start:.2f}")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        print("browser_probe_failed")
        raise SystemExit(1) from None
