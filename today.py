"""
Calculates GitHub stats (repos, stars, commits, followers, lines of code) and your age,
then writes them into copies of dark_mode.svg and light_mode.svg.

SAFE BY DEFAULT: the card in your repo is NOT changed. Updated copies are written to the
`preview/` folder. Set UPDATE_CARD=true only if you later want the real files overwritten.

Environment variables:
  ACCESS_TOKEN  (required) GitHub personal access token
  USER_NAME     (required) your GitHub username
  BIRTHDAY      (optional) YYYY-MM-DD, used for the Uptime line; keep it in a secret
  UPDATE_CARD   (optional) 'true' to overwrite dark_mode.svg / light_mode.svg. Default: false
"""
import datetime
import json
import os
import sys
import time

import requests
from dateutil import relativedelta
from lxml import etree

API = "https://api.github.com/graphql"
CACHE_FILE = "cache/loc_cache.json"
MAX_COMMITS_PER_REPO = 20000   # skip enormous repos so the run stays fast
SKIP_FORKS = True              # forks usually hold other people's history
ALL_AFFILIATIONS = ["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"]


# --------------------------------------------------------------------------- API
def gql(query, variables, retries=3):
    headers = {"Authorization": "bearer " + os.environ["ACCESS_TOKEN"]}
    for attempt in range(retries):
        r = requests.post(API, json={"query": query, "variables": variables}, headers=headers, timeout=60)
        if r.status_code == 200:
            body = r.json()
            if "errors" in body and "data" not in body:
                raise RuntimeError(body["errors"])
            return body["data"]
        if r.status_code in (502, 503, 504) and attempt < retries - 1:
            time.sleep(3 * (attempt + 1))
            continue
        raise RuntimeError(f"GitHub API returned {r.status_code}: {r.text[:300]}")


def get_user(login):
    data = gql("query($l:String!){user(login:$l){id createdAt followers{totalCount}}}", {"l": login})
    u = data["user"]
    return u["id"], u["createdAt"], u["followers"]["totalCount"]


def list_repos(login, affiliations):
    """Every repo the user owns / collaborates on, with the info we need."""
    query = """
    query($l:String!,$aff:[RepositoryAffiliation],$cursor:String){
      user(login:$l){
        repositories(first:50, after:$cursor, ownerAffiliations:$aff){
          nodes{
            nameWithOwner isFork stargazerCount
            defaultBranchRef{target{... on Commit{history{totalCount}}}}
          }
          pageInfo{hasNextPage endCursor}
        }
      }
    }"""
    repos, cursor = [], None
    while True:
        d = gql(query, {"l": login, "aff": affiliations, "cursor": cursor})["user"]["repositories"]
        repos += d["nodes"]
        if not d["pageInfo"]["hasNextPage"]:
            return repos
        cursor = d["pageInfo"]["endCursor"]


def count_commits(login, created_at):
    """Total commit contributions, one calendar year at a time (API limit is 1 year)."""
    query = """
    query($l:String!,$from:DateTime!,$to:DateTime!){
      user(login:$l){contributionsCollection(from:$from,to:$to){
        totalCommitContributions restrictedContributionsCount}}}"""
    start = datetime.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    now = datetime.datetime.now(datetime.timezone.utc)
    total = 0
    while start < now:
        end = min(start + datetime.timedelta(days=364), now)
        c = gql(query, {"l": login, "from": start.isoformat(), "to": end.isoformat()})
        c = c["user"]["contributionsCollection"]
        total += c["totalCommitContributions"] + c["restrictedContributionsCount"]
        start = end + datetime.timedelta(seconds=1)
    return total


def repo_loc(name_with_owner, user_id):
    """Lines added / deleted in commits authored by the user on the default branch."""
    owner, name = name_with_owner.split("/")
    query = """
    query($o:String!,$n:String!,$uid:ID!,$cursor:String){
      repository(owner:$o,name:$n){defaultBranchRef{target{... on Commit{
        history(first:100, after:$cursor, author:{id:$uid}){
          pageInfo{hasNextPage endCursor}
          nodes{additions deletions}}}}}}}"""
    added = deleted = mine = 0
    cursor = None
    while True:
        ref = gql(query, {"o": owner, "n": name, "uid": user_id, "cursor": cursor})["repository"]["defaultBranchRef"]
        if not ref:
            return 0, 0, 0
        h = ref["target"]["history"]
        for node in h["nodes"]:
            added += node["additions"]
            deleted += node["deletions"]
            mine += 1
        if not h["pageInfo"]["hasNextPage"]:
            return added, deleted, mine
        cursor = h["pageInfo"]["endCursor"]


def count_loc(repos, user_id):
    """Sums lines of code over all repos, re-checking only repos whose commit count changed."""
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    try:
        with open(CACHE_FILE) as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}

    new_cache, add_total, del_total = {}, 0, 0
    for repo in repos:
        if SKIP_FORKS and repo["isFork"]:
            continue
        ref = repo["defaultBranchRef"]
        if not ref:                         # empty repo
            continue
        total_commits = ref["target"]["history"]["totalCount"]
        if total_commits > MAX_COMMITS_PER_REPO:
            print("  skipping very large repo:", repo["nameWithOwner"])
            continue
        key = repo["nameWithOwner"]
        old = cache.get(key)
        if old and old["commits"] == total_commits:
            entry = old
        else:
            a, d, m = repo_loc(key, user_id)
            entry = {"commits": total_commits, "add": a, "del": d, "mine": m}
        new_cache[key] = entry
        add_total += entry["add"]
        del_total += entry["del"]
    with open(CACHE_FILE, "w") as f:
        json.dump(new_cache, f, indent=1)
    return add_total, del_total


# --------------------------------------------------------------------------- age
def age_string(birthday):
    d = relativedelta.relativedelta(datetime.datetime.today(), birthday)
    def unit(n, word): return f"{n} {word}{'' if n == 1 else 's'}"
    return f"{unit(d.years, 'year')}, {unit(d.months, 'month')}, {unit(d.days, 'day')}"


# --------------------------------------------------------------------------- SVG
def set_text(root, element_id, text):
    el = root.find(f".//*[@id='{element_id}']")
    if el is not None:
        el.text = text


def justify(root, element_id, value, length=0, min_gap=" "):
    """Sets the value, then resizes the dot leader before it so the line keeps its width.
    min_gap is what separates label and value when the value fills its whole slot."""
    text = f"{value:,}" if isinstance(value, int) else str(value)
    set_text(root, element_id, text)
    gap = max(0, length - len(text))
    dots = {0: min_gap, 1: " ", 2: ". "}[gap] if gap <= 2 else " " + "." * gap + " "
    set_text(root, element_id + "_dots", dots)


def write_svg(src, dest, stats):
    tree = etree.parse(src)
    root = tree.getroot()
    if stats.get("age"):
        set_text(root, "age_data", stats["age"])
    justify(root, "repo_data", stats["repos"], 6)
    justify(root, "contrib_data", stats["contributed"])
    justify(root, "star_data", stats["stars"], 14)
    justify(root, "commit_data", stats["commits"], 22)
    justify(root, "follower_data", stats["followers"], 10)
    justify(root, "loc_data", stats["loc_net"], 9)
    justify(root, "loc_add", stats["loc_add"])
    justify(root, "loc_del", stats["loc_del"], 7, min_gap="")
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    tree.write(dest, encoding="utf-8", xml_declaration=True)


# --------------------------------------------------------------------------- main
def main():
    for var in ("ACCESS_TOKEN", "USER_NAME"):
        if not os.environ.get(var):
            sys.exit(f"Missing environment variable: {var}")
    login = os.environ["USER_NAME"]
    update_card = os.environ.get("UPDATE_CARD", "false").lower() == "true"

    user_id, created_at, followers = get_user(login)
    owned = list_repos(login, ["OWNER"])
    contributed = list_repos(login, ALL_AFFILIATIONS)
    added, deleted = count_loc(contributed, user_id)

    stats = {
        "repos": len(owned),
        "contributed": len(contributed),
        "stars": sum(r["stargazerCount"] for r in owned),
        "commits": count_commits(login, created_at),
        "followers": followers,
        "loc_add": added,
        "loc_del": deleted,
        "loc_net": added - deleted,
    }
    birthday = os.environ.get("BIRTHDAY")
    if birthday:
        stats["age"] = age_string(datetime.datetime.strptime(birthday, "%Y-%m-%d"))

    for name in ("dark_mode.svg", "light_mode.svg"):
        dest = name if update_card else os.path.join("preview", name)
        write_svg(name, dest, stats)

    print("Stats:", {k: v for k, v in stats.items() if k != "age"})
    print("Card UPDATED in place." if update_card else
          "Card NOT changed. Updated copies saved in the preview/ folder.")


if __name__ == "__main__":
    main()
