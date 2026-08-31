# -*- coding: utf-8 -*-
"""调试脚本：打开微博 SSO 登录页，截图并列出所有 img 元素，诊断二维码选择器失效原因。
用法: uv run python debug_weibo_login.py [mobile|desktop]
"""
import asyncio
import sys

from playwright.async_api import async_playwright

URL = "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog"
SHOT = r"E:\workspace\ai-sentiment\data\debug_weibo_login.png"
MODE = sys.argv[1] if len(sys.argv) > 1 else "desktop"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1") if MODE == "mobile" else \
     "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) " \
     "Chrome/144.0.0.0 Safari/537.36"


async def main():
    print("MODE:", MODE)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        page = await browser.new_page(viewport={"width": 1280, "height": 900}, user_agent=UA)
        try:
            await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print("GOTO ERR:", e)
        await asyncio.sleep(10)
        print("FINAL URL:", page.url)
        print("TITLE:", await page.title())
        imgs = await page.eval_on_selector_all(
            "img", "els => els.map(e => (e.className||'') + ' | src=' + (e.src||'').slice(0, 100))")
        print("IMG COUNT:", len(imgs))
        for i, im in enumerate(imgs[:30]):
            print(f"IMG[{i}]: {im}")
        # 二维码常见特征：canvas 或 dataurl img
        canvases = await page.eval_on_selector_all(
            "canvas", "els => els.map(e => e.className + ' ' + e.width + 'x' + e.height)")
        print("CANVAS COUNT:", len(canvases), canvases[:10])
        await page.screenshot(path=SHOT, full_page=True)
        print("SCREENSHOT:", SHOT)
        await browser.close()


asyncio.run(main())
