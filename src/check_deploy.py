"""Run from your project folder:  python check_deploy.py
Checks that routes.py, models.py and templates/ belong to the same version of the update."""
import ast, os, re, sys

root = sys.argv[1] if len(sys.argv) > 1 else "."
routes_path, models_path, tpl_dir = (os.path.join(root, p) for p in ("routes.py", "models.py", "templates"))

defined = {"static"}   # Flask provides this one
tree = ast.parse(open(routes_path, encoding="utf-8").read())
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and any(
            isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "route" for d in node.decorator_list):
        defined.add(node.name)

used = {}
for name in sorted(os.listdir(tpl_dir)):
    if name.endswith(".html"):
        for m in re.finditer(r"url_for\(\s*['\"](\w+)['\"]", open(os.path.join(tpl_dir, name), encoding="utf-8").read()):
            used.setdefault(m.group(1), set()).add(name)

problems = 0
missing = {e: f for e, f in used.items() if e not in defined}
if missing:
    problems += 1
    print("MISSING ROUTES (a template calls them, routes.py does not define them):")
    for endpoint, files in sorted(missing.items()):
        print(f"  - {endpoint}   used in: {', '.join(sorted(files))}")
    print("  -> Your routes.py is older than your templates. Replace it with the routes.py from the update.\n")

models = open(models_path, encoding="utf-8").read()
for marker, why in (("class PhoneOTP", "phone verification"), ("phone_verified", "phone verification"),
                    ("paystack_recipient_code", "automatic payouts"), ("failure_reason", "automatic payouts"),
                    ("class Payment(", "payments")):
    if marker not in models:
        problems += 1
        print(f"OLD models.py: '{marker}' not found ({why}). Replace models.py with the one from the update.")

app_path = os.path.join(root, "app.py")
if os.path.exists(app_path):
    app_src = open(app_path, encoding="utf-8").read()
    for marker, why in (("add_missing_schema", "automatic database updates"), ("ProxyFix", "correct visitor IP / https behind a proxy")):
        if marker not in app_src:
            problems += 1
            print(f"OLD app.py: '{marker}' not found ({why}). Replace app.py with the one from the update.")

routes_src = open(routes_path, encoding="utf-8").read()
if "import momo" in routes_src and not os.path.exists(os.path.join(root, "momo.py")):
    problems += 1
    print("MISSING FILE: routes.py imports momo, but momo.py is not in the project folder. Add momo.py from the update.")
for marker, why in (("provider = db.Column", "MoMo payment/payout tracking"), ("class CreditEntry", "rewards and referrals")):
    if marker not in models:
        problems += 1
        print(f"OLD models.py: '{marker}' not found ({why}). Replace models.py with the one from the update.")

print("ALL GOOD: routes.py, models.py and templates match." if not problems else "\nFix the items above, restart the app, then run this again.")
sys.exit(1 if problems else 0)
