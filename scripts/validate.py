#!/usr/bin/env python3
"""Config-driven post validation — the core quality gate.

  python3 validate.py --config autoblog.config.json [--repo .] [--scope all|future]

Checks per post:
  - filename matches content.filenamePattern; date/slug agree with frontmatter
  - required frontmatter fields present and non-empty; constant fields match
  - description within frontmatter.descriptionMaxChars
  - CTA snippet present (error) and is the final content line (warning)
  - body word count >= editorial.wordCount.min
  - no banned phrases (case-insensitive, body text)
  - cluster value exists in content.clustersFile (when configured)
  - internal post links (matching content.urlPattern) resolve to a known post
    that publishes on or before this post's date  ← "never link forward in time"
Corpus-wide:
  - at most cadence.postsPerDayMax posts per date
  - at most cadence.postsPerWeek posts per ISO week (future posts only)
    Set the optional cadence.enforceFrom (ISO date) to the date the current
    cadence policy took effect. Queued posts dated before it were scheduled
    under an older policy, so they downgrade to warnings instead of errors:
    tightening a site's cadence should not permanently red-light the gate over
    content that is already reviewed and merged. A week is only downgraded when
    EVERY post in it predates enforceFrom, so a new batch cannot hide behind old
    content. Unset (the default) enforces everywhere.
  - unique slugs
  - cadence.mode (default "calendar"). "gap" and "off" police every post that can
    publish (review_state fact-checked) dated on or after cadence.gapSince:
      gap: each must carry gap_query (the Search Console query it answers),
           gap_impressions (> 0, from GSC) and gap_checked (date of that GSC read,
           at most GAP_CHECK_MAX_AGE days before the post's date), and no two may
           fall within 7 days of each other (at most 1 post per rolling week).
      off: none may exist; the site gets no new posts.
    Posts dated before gapSince are grandfathered. Drafts are never policed.

Exit 0 = clean (warnings allowed), 1 = errors found, 2 = config/setup problem.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _common import Post, iter_posts, load_clusters, load_config, parse_date, today, url_pattern_regex

MD_LINK_RE = re.compile(r"\]\((/[^)\s]+)\)")
GAP_CHECK_MAX_AGE = 14  # days between the GSC read and the post's date
GAP_FIELDS = ("gap_query", "gap_impressions", "gap_checked")


def gap_rule_errors(posts: list, cfg: dict) -> list[str]:
    """cadence.mode gap/off: the gap-driven trickle (decided 2026-12-19).

    No calendar refills. A post exists only for a real Search Console gap, checked
    against GSC when it was written, at most one per rolling 7 days; "off" sites get
    no new posts at all.
    """
    mode = cfg["cadence"].get("mode") or "calendar"
    if mode == "calendar":
        return []
    since_raw = cfg["cadence"].get("gapSince")
    if not since_raw:
        return [f"cadence.mode={mode!r} needs cadence.gapSince (the date the rule took effect)"]
    since = parse_date(since_raw)
    live = sorted((p for p in posts
                   if p.date >= since and p.fm.get("review_state") == "fact-checked"),
                  key=lambda p: p.date)
    errors: list[str] = []
    if mode == "off":
        for p in live:
            errors.append(f"{p.path.name}: cadence.mode is 'off' (no new posts on this site "
                          f"since {since}); set review_state: draft")
        return errors
    for p in live:
        missing = [f for f in GAP_FIELDS if p.fm.get(f) in (None, "", [])]
        if missing:
            errors.append(f"{p.path.name}: gap mode needs Search Console evidence in frontmatter: "
                          f"missing {', '.join(missing)}")
            continue
        try:
            impr = int(str(p.fm["gap_impressions"]).replace(",", ""))
        except ValueError:
            impr = 0
        if impr <= 0:
            errors.append(f"{p.path.name}: gap_impressions must be a positive number from GSC")
        try:
            checked = parse_date(p.fm["gap_checked"])
        except ValueError:
            errors.append(f"{p.path.name}: unparseable gap_checked {p.fm['gap_checked']!r}")
            continue
        if (p.date - checked).days > GAP_CHECK_MAX_AGE:
            errors.append(f"{p.path.name}: gap_checked {checked} is more than {GAP_CHECK_MAX_AGE} "
                          f"days before the post date {p.date}; re-check the gap in GSC")
    for a, b in zip(live, live[1:]):
        if (b.date - a.date).days < 7:
            errors.append(f"gap mode allows 1 post per 7 days: {a.path.name} ({a.date}) and "
                          f"{b.path.name} ({b.date})")
    return errors


def body_word_count(body: str) -> int:
    text = re.sub(r"\{%.*?%\}", " ", body)          # liquid tags
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)  # images
    text = re.sub(r"\]\([^)]*\)", "]", text)          # link targets
    text = re.sub(r"[#>*`|_-]+", " ", text)
    return len(text.split())


def validate_post(post: Post, cfg: dict, clusters: set | None,
                  post_dates: dict, url_re: re.Pattern) -> tuple[list, list]:
    errors: list[str] = list(post.problems)
    warnings: list[str] = []
    fmcfg = cfg["content"]["frontmatter"]
    fm, body = post.fm, post.body

    for field in fmcfg["required"]:
        v = fm.get(field)
        if v is None or v == "" or v == []:
            errors.append(f"missing/empty required frontmatter field: {field}")
    for field, expected in fmcfg["constant"].items():
        if field in fm and fm[field] != expected:
            errors.append(f"frontmatter {field}={fm[field]!r}, must be {expected!r}")

    fm_slug = str(fm.get("slug", "")) if "slug" in fm else post.slug
    if fm_slug and post.slug and fm_slug != post.slug:
        errors.append(f"slug mismatch: filename {post.slug!r} vs frontmatter {fm_slug!r}")
    fm_date = fm.get(fmcfg["dateField"])
    if fm_date is not None:
        try:
            if parse_date(fm_date) != post.date:
                errors.append(f"date mismatch: filename {post.date} vs frontmatter {fm_date!r}")
        except ValueError:
            errors.append(f"unparseable frontmatter date: {fm_date!r}")

    desc = str(fm.get("description", ""))
    if desc and not (fmcfg["descriptionMinChars"] <= len(desc) <= fmcfg["descriptionMaxChars"]):
        errors.append(f"description {len(desc)} chars (want {fmcfg['descriptionMinChars']}-{fmcfg['descriptionMaxChars']})")

    cta = cfg["content"]["ctaSnippet"]
    if cta:
        if cta not in body:
            errors.append("CTA snippet missing (file incomplete?)")
        elif not body.rstrip().endswith(cta):
            warnings.append("CTA snippet is not the final content line")

    wc = body_word_count(body)
    # A post that carries an interactive tool (frontmatter `tool:`) is a tool page, not an
    # article: the tool is the content, and padding its text to an article's length is the
    # filler the sites are meant to avoid. The minimum does not apply to it. (gempeek gold
    # calculator, 2026-12-05.)
    if wc < cfg["editorial"]["wordCount"]["min"] and not fm.get("tool"):
        errors.append(f"body {wc} words (min {cfg['editorial']['wordCount']['min']})")

    lower = body.lower()
    for phrase in cfg["editorial"]["bannedPhrases"]:
        if phrase.lower() in lower:
            errors.append(f"banned phrase present: {phrase!r}")

    cluster_field = fmcfg["clusterField"]
    if clusters is not None and cluster_field in fm:
        if str(fm[cluster_field]) not in clusters:
            errors.append(f"unknown cluster: {fm[cluster_field]!r}")

    # Forward-link rule: a queue post linking to a later-dated post would be
    # broken on its own publish day → error. A published post linking to a
    # still-future post is the deliberate reverse-link pattern → warning only.
    now = today()
    for target in MD_LINK_RE.findall(body):
        path = target.split("#")[0].split("?")[0]
        m = url_re.match(path)
        if not m:
            continue  # not a post URL; linkcheck.py covers it post-build
        slug = m.group("slug")
        if slug not in post_dates:
            errors.append(f"links to unknown post: {path}")
        elif post.date > now and post_dates[slug] > post.date:
            errors.append(f"links to post published later: {path} ({post_dates[slug]})")
        elif post.date <= now < post_dates[slug]:
            warnings.append(f"reverse-link to still-future post: {path} ({post_dates[slug]})")

    return errors, warnings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--scope", choices=["all", "future"], default="all",
                    help="future = only posts dated after today (plus corpus-wide checks)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    repo = Path(args.repo)
    posts = iter_posts(cfg, repo)
    clusters = load_clusters(cfg, repo)
    url_re = url_pattern_regex(cfg)
    post_dates = {p.slug: p.date for p in posts if p.slug}

    now = today()
    targets = posts if args.scope == "all" else [p for p in posts if p.date > now]

    total_errors = 0
    total_warnings = 0
    for post in targets:
        errors, warnings = validate_post(post, cfg, clusters, post_dates, url_re)
        for e in errors:
            print(f"ERROR {post.path.name}: {e}")
        for w in warnings:
            print(f"warn  {post.path.name}: {w}")
        total_errors += len(errors)
        total_warnings += len(warnings)

    # corpus-wide checks always run on everything
    by_date: dict = {}
    for p in posts:
        by_date.setdefault(p.date, []).append(p.path.name)
    # cadence.enforceFrom (optional, ISO date): the date the CURRENT cadence policy
    # took effect. Posts scheduled before it were queued under an older policy, so
    # judging them by today's caps reports a violation nobody can act on without
    # rewriting already-reviewed content. Those are reported as warnings instead.
    # Unset (the default) means enforce everywhere, so existing sites are unchanged.
    enforce_from = cfg["cadence"].get("enforceFrom")
    if enforce_from:
        enforce_from = parse_date(enforce_from)

    def _cadence_grandfathered(d) -> bool:
        return enforce_from is not None and d < enforce_from

    cap = cfg["cadence"]["postsPerDayMax"]
    for d, names in sorted(by_date.items()):
        # the day cap is queue discipline — history is grandfathered
        if d > now and len(names) > cap:
            if _cadence_grandfathered(d):
                print(f"WARN {d}: {len(names)} posts on one day (max {cap}), "
                      f"queued before cadence.enforceFrom {enforce_from}: {', '.join(names)}")
                total_warnings += 1
            else:
                print(f"ERROR {d}: {len(names)} posts on one day (max {cap}): {', '.join(names)}")
                total_errors += 1
    week_cap = cfg["cadence"]["postsPerWeek"]
    by_week: dict = {}
    for p in posts:
        if p.date > now:
            by_week.setdefault(p.date.isocalendar()[:2], []).append(p.path.name)
    for wk, names in sorted(by_week.items()):
        # the week cap is queue discipline too — history is grandfathered
        if len(names) > week_cap:
            # a week is grandfathered only if EVERY post in it predates enforceFrom;
            # a week that straddles the policy start still errors, so a new batch can
            # never hide behind old content.
            week_dates = [p.date for p in posts
                          if p.date > now and p.date.isocalendar()[:2] == wk]
            if week_dates and all(_cadence_grandfathered(d) for d in week_dates):
                print(f"WARN week {wk[0]}-W{wk[1]:02d}: {len(names)} posts in one week "
                      f"(max {week_cap}), queued before cadence.enforceFrom {enforce_from}: "
                      f"{', '.join(sorted(names))}")
                total_warnings += 1
            else:
                print(f"ERROR week {wk[0]}-W{wk[1]:02d}: {len(names)} posts in one week "
                      f"(max {week_cap}): {', '.join(sorted(names))}")
                total_errors += 1
    for e in gap_rule_errors(posts, cfg):
        print(f"ERROR {e}")
        total_errors += 1
    seen: dict = {}
    for p in posts:
        if p.slug and p.slug in seen:
            print(f"ERROR duplicate slug {p.slug!r}: {seen[p.slug]} and {p.path.name}")
            total_errors += 1
        seen[p.slug] = p.path.name

    print(f"\nchecked {len(targets)} posts ({len(posts)} in corpus): "
          f"{total_errors} errors, {total_warnings} warnings")
    return 1 if total_errors else 0


if __name__ == "__main__":
    sys.exit(main())
