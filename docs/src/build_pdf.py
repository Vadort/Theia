"""Génère les PDF de docs/ (services et cycle de vie, guides administrateur et utilisateur) depuis leur source HTML (Chromium via Playwright).

Usage : uv run --no-project --with playwright python docs/src/build_pdf.py <source.html absolu> <sortie.pdf>
"""
import sys, asyncio
from playwright.async_api import async_playwright
async def main(src, out, dark):
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width":1300,"height":900}, color_scheme="dark" if dark else "light")
        await pg.goto("file://"+src)
        await pg.wait_for_timeout(1500)
        await pg.pdf(path=out, prefer_css_page_size=True, print_background=True)
        await b.close()
asyncio.run(main(sys.argv[1], sys.argv[2], True))