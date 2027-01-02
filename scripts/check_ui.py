import urllib.request
import sys

sys.stdout.reconfigure(encoding="utf-8")
BASE = "http://127.0.0.1:5000"

def check(path, label=""):
    try:
        r = urllib.request.urlopen(BASE + path, timeout=5)
        body = r.read().decode("utf-8")
        print(f"[{r.status}] {label or path} ({len(body)} bytes)")
        return body
    except Exception as e:
        print(f"[ERR] {label or path}: {e}")
        return ""

# Check main routes
html = check("/", "Main page (workstation)")
check("/static/ws.css", "ws.css")
check("/static/ws/core.js", "ws/core.js")
check("/static/ws/shell.js", "ws/shell.js")
check("/static/cosmic.js", "cosmic.js")
check("/static/cosmic.css", "cosmic.css")
check("/api/v2/health", "API health")
check("/api/v2/meta", "API meta")

# Print the key parts of the HTML
if html:
    import re
    title_m = re.search(r"<title>(.*?)</title>", html)
    print(f"\nTitle: {title_m.group(1) if title_m else 'N/A'}")
    
    css_links = re.findall(r'href="([^"]+\.css[^"]*)"', html)
    print(f"CSS: {css_links}")
    
    js_links = re.findall(r'src="([^"]+\.js[^"]*)"', html)
    print(f"JS: {js_links}")
    
    # Find key structural elements
    has_rail = "class=\"rail\"" in html or 'class="rail"' in html
    has_shell = "class=\"shell\"" in html or 'class="shell"' in html
    has_workstation = "workstation" in html.lower()
    has_bento = "bento" in html
    
    print(f"\nStructure: rail={has_rail}, shell={has_shell}, workstation={has_workstation}, bento={has_bento}")
    print("\nFirst 2000 chars of body:")
    body_start = html.find("<body>")
    print(html[body_start:body_start+2000])
