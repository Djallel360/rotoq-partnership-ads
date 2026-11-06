import requests, ad_config
h = {"Authorization": ad_config.CLICKUP_TOKEN}
me = requests.get("https://api.clickup.com/api/v2/user", headers=h, timeout=30).json()["user"]
print(f"Token belongs to: {me['id']}  {me['username']}  {me['email']}\n")
for t in requests.get("https://api.clickup.com/api/v2/team", headers=h, timeout=30).json()["teams"]:
    print(f"Workspace {t['id']}  ({t['name']})")
    for m in t.get("members", []):
        u = m["user"]
        print(f"   {u['id']}  {u.get('username')}  {u.get('email')}")