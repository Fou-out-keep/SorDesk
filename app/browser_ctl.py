from __future__ import annotations

import logging
from typing import Any

import httpx

from .config import config

logger = logging.getLogger("recommend.browser")


class ChromeCDPController:
    """High-accuracy browser automation by attaching to the user's running Chrome via CDP."""

    async def status(self) -> dict[str, Any]:
        url = f"{config.chrome_cdp_url}/json/version"
        try:
            async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
                r = await client.get(url)
                r.raise_for_status()
                ver = r.json()
                tabs_r = await client.get(f"{config.chrome_cdp_url}/json/list")
                tabs = [
                    {"title": t.get("title", ""), "url": t.get("url", "")}
                    for t in (tabs_r.json() if tabs_r.status_code == 200 else [])
                    if t.get("type") == "page"
                ]
                return {
                    "connected": True,
                    "browser": ver.get("Browser", "Chrome"),
                    "tab_count": len(tabs),
                    "tabs": tabs[:15],
                }
        except Exception as exc:
            return {
                "connected": False,
                "error": f"未检测到 Chrome 调试端口 ({config.chrome_cdp_url}): {exc}",
                "hint": "请先运行 scripts/start_chrome_cdp.sh 启动带调试端口的 Chrome",
                "tab_count": 0,
                "tabs": [],
            }

    async def _with_browser(self, fn):
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(config.chrome_cdp_url, timeout=5000)
            try:
                return await fn(browser)
            finally:
                await browser.close()

    def _all_pages(self, browser) -> list[Any]:
        pages = []
        for ctx in browser.contexts:
            pages.extend(ctx.pages)
        return pages

    async def list_tabs(self) -> list[dict[str, Any]]:
        async def _run(browser):
            out = []
            for idx, page in enumerate(self._all_pages(browser)):
                try:
                    title = await page.title()
                except Exception:
                    title = ""
                out.append({"index": idx, "title": title, "url": page.url})
            return out

        return await self._with_browser(_run)

    async def open_url(self, url: str, new_tab: bool = True) -> dict[str, Any]:
        if not url.startswith(("http://", "https://")):
            url = "https://" + url

        async def _run(browser):
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            if not new_tab and ctx.pages:
                page = ctx.pages[-1]
            else:
                page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            await page.bring_to_front()
            return {"title": await page.title(), "url": page.url}

        return await self._with_browser(_run)

    async def switch_tab(self, query: str) -> dict[str, Any]:
        q = query.strip().lower()

        async def _run(browser):
            pages = self._all_pages(browser)
            for idx, page in enumerate(pages):
                title = (await page.title()).lower()
                url = page.url.lower()
                if q in title or q in url:
                    await page.bring_to_front()
                    return {"matched": True, "index": idx, "title": await page.title(), "url": page.url}
            return {
                "matched": False,
                "message": f"未找到包含「{query}」的标签页",
                "tabs": [{"title": await p.title(), "url": p.url} for p in pages[:12]],
            }

        return await self._with_browser(_run)

    async def _pick_page(self, browser, tab_query: str = ""):
        pages = self._all_pages(browser)
        if not pages:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            return await ctx.new_page()
        if tab_query:
            q = tab_query.strip().lower()
            for page in pages:
                title = (await page.title()).lower()
                if q in title or q in page.url.lower():
                    await page.bring_to_front()
                    return page
        # Prefer the last non-blank page
        for page in reversed(pages):
            if page.url and not page.url.startswith(("chrome://", "about:")):
                await page.bring_to_front()
                return page
        return pages[-1]

    async def click_text(self, text: str, tab_query: str = "") -> dict[str, Any]:
        async def _run(browser):
            page = await self._pick_page(browser, tab_query)
            locator = page.get_by_text(text, exact=False).first
            await locator.wait_for(state="visible", timeout=6000)
            await locator.scroll_into_view_if_needed(timeout=3000)
            await locator.click(timeout=5000)
            await page.wait_for_timeout(400)
            return {"clicked": text, "title": await page.title(), "url": page.url}

        return await self._with_browser(_run)

    async def fill_and_send(self, text: str, tab_query: str = "", press_enter: bool = True) -> dict[str, Any]:
        selectors = [
            "#prompt-textarea",
            "div[contenteditable='true'][role='textbox']",
            "rich-textarea div[contenteditable='true']",
            "textarea[placeholder]",
            "textarea",
            "div[contenteditable='true']",
            "input[type='text']",
            "input[type='search']",
        ]

        async def _run(browser):
            page = await self._pick_page(browser, tab_query)
            target = None
            used_sel = ""
            for sel in selectors:
                loc = page.locator(sel).last
                try:
                    if await loc.is_visible(timeout=800):
                        target = loc
                        used_sel = sel
                        break
                except Exception:
                    continue
            if target is None:
                raise RuntimeError("当前网页未找到可见的文本输入框")

            await target.click(timeout=3000)
            tag = await target.evaluate("el => el.tagName.toLowerCase()")
            if tag in ("textarea", "input"):
                await target.fill(text, timeout=5000)
            else:
                await page.keyboard.insert_text(text)

            if press_enter:
                await page.wait_for_timeout(150)
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(500)

            return {
                "sent": True,
                "selector": used_sel,
                "text_preview": text[:120],
                "title": await page.title(),
                "url": page.url,
            }

        return await self._with_browser(_run)

    async def page_snapshot(self, tab_query: str = "") -> dict[str, Any]:
        async def _run(browser):
            page = await self._pick_page(browser, tab_query)
            info = await page.evaluate(
                """() => {
                    const items = [];
                    const nodes = document.querySelectorAll('a, button, [role="button"], [role="link"], nav li, aside a');
                    for (const el of nodes) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 10 || r.height < 10) continue;
                        const t = (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');
                        if (t && t.length <= 80 && !items.includes(t)) {
                            items.push(t);
                            if (items.length >= 45) break;
                        }
                    }
                    const bodyText = (document.body?.innerText || '').replace(/\\s+/g, ' ').slice(0, 1200);
                    return { interactive: items, text_preview: bodyText };
                }"""
            )
            return {
                "title": await page.title(),
                "url": page.url,
                **info,
            }

        return await self._with_browser(_run)

    async def video_seek(
        self,
        target_seconds: float | None = None,
        delta_seconds: float | None = None,
        tab_query: str = "",
    ) -> dict[str, Any]:
        """Exact HTML5 <video> seeking via Chrome CDP (15ms, 0.01s precision, zero blind clicks)."""

        async def _run(browser):
            page = await self._pick_page(browser, tab_query)
            js = """({target, delta}) => {
                const pickVideo = (doc) => {
                    const vids = Array.from(doc.querySelectorAll('video')).filter(v => v.readyState >= 1 || v.duration > 0);
                    if (!vids.length) return null;
                    vids.sort((a, b) => {
                        const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                        return (rb.width * rb.height) - (ra.width * ra.height);
                    });
                    return vids[0];
                };
                let v = pickVideo(document);
                if (!v) {
                    for (const f of document.querySelectorAll('iframe')) {
                        try {
                            if (f.contentDocument) {
                                v = pickVideo(f.contentDocument);
                                if (v) break;
                            }
                        } catch (e) {}
                    }
                }
                if (!v) return {ok: false, error: '当前网页未找到可控制的 HTML5 视频播放器'};
                const before = Number(v.currentTime || 0);
                const dur = Number.isFinite(v.duration) ? Number(v.duration) : 0;
                let dest = before;
                if (target !== null && target !== undefined) {
                    dest = Number(target);
                } else if (delta !== null && delta !== undefined) {
                    dest = before + Number(delta);
                }
                if (dur > 0) dest = Math.max(0, Math.min(dur - 0.5, dest));
                else dest = Math.max(0, dest);
                v.currentTime = dest;
                return {ok: true, before_sec: before, after_sec: Number(v.currentTime || dest), duration_sec: dur, paused: Boolean(v.paused)};
            }"""
            res = await page.evaluate(js, {"target": target_seconds, "delta": delta_seconds})
            if isinstance(res, dict):
                res["title"] = await page.title()
                res["url"] = page.url
                res["source"] = "cdp"
            return res

        return await self._with_browser(_run)


chrome_ctl = ChromeCDPController()
