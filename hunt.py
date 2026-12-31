"""Suche nach dem Commit, der etwas rot gemacht hat, über beide Repos.

plan() ist eine reine Funktion: sie bekommt alle bisherigen Messungen und sagt,
was als Nächstes zu messen ist, oder das Ergebnis. Dadurch gibt es keinen
Zwischenstand, der nach einem Neustart des Dienstes fehlen könnte.

Eine Messung heißt (uclibc, test, nr); nr 1 ist die Wiederholung zur Kontrolle.
Ihr Ausgang ist good, bad oder skip (baut nicht, Infrastruktur).
"""


class Need(Exception):
    """Diese Messung fehlt noch."""


def plan(good, bad, seen, commits):
    """good/bad: Paare (uclibc, test). seen: {(uclibc, test, nr): Ausgang}.
    commits(repo, a, b) liefert (Anfang, Liste): die Commits nach Anfang bis
    einschließlich b, älteste zuerst; Anfang ist a oder ein Ersatz dafür, wenn
    die Historie umgeschrieben wurde.

    Liefert ("need", Messung, Zahl der noch möglichen Commits) oder
    ("done", Ergebnis)."""
    left = [None]

    def ask(u, t, nr=0):
        if (u, t, nr) not in seen:
            raise Need((u, t, nr))
        return seen[u, t, nr]

    def done(kind, text, **more):
        return "done", {"kind": kind, "text": text, **more}

    try:
        # Erst das letzte grüne Paar mit der heutigen Umgebung: ist es jetzt
        # auch rot, liegt es an Toolchain, Kernel-Image oder der CI selbst.
        first = ask(*good)
        if first == "bad":
            return done("env", "auch der letzte grüne Stand ist jetzt rot, also liegt es nicht am "
                               "Code: Toolchain, Kernel-Image, CI oder ein Wackler")
        if first == "skip":
            return done("unknown", "der letzte grüne Stand lässt sich nicht mehr messen")
        (gu, gt), (bu, bt) = good, bad
        if good == bad:
            return done("flaky", "mit denselben Commits mal grün, mal rot")
        if gu != bu and gt != bt:
            # Beide Repos haben sich geändert: uClibc neu, Testsuite alt
            cross = ask(bu, gt)
            if cross == "bad":
                bt = gt
            elif cross == "good":
                gu = bu
            else:
                cross = ask(gu, bt)
                if cross == "skip":
                    return done("unknown", "gemischte Stände der beiden Repos bauen nicht")
                if cross == "bad":
                    bu = gu
                else:
                    gt = bt
        if gu != bu:
            repo, a, b = "uclibc-ng", gu, bu
            pair = lambda c: (c, bt)
        else:
            repo, a, b = "uclibc-ng-test", gt, bt
            pair = lambda c: (bu, c)
        base, chain = commits(repo, a, b)
        left[0] = len(chain)
        if base != a and ask(*pair(base)) != "good":
            return done("unknown", "die Historie wurde umgeschrieben, und schon ihr "
                                   "gemeinsamer Anfang ist nicht grün", repo=repo)
        if not chain:
            return done("unknown", "der rote Stand ist älter als der grüne", repo=repo)
        lo, hi = -1, len(chain) - 1         # chain[lo] ist grün, chain[hi] rot
        while hi - lo > 1:
            left[0] = hi - lo
            mid = (lo + hi) // 2
            for i in sorted(range(lo + 1, hi), key=lambda i: abs(i - mid)):
                got = ask(*pair(chain[i]))
                if got != "skip":
                    break
            else:
                return done("unknown", f"einer von {hi - lo} Commits, die dazwischen bauen nicht",
                            repo=repo, suspects=chain[lo + 1:hi + 1])
            if got == "bad":
                hi = i
            else:
                lo = i
        left[0] = 1
        before = chain[lo] if lo >= 0 else base
        sure = ask(*pair(chain[hi]), 1) == "bad" and ask(*pair(before), 1) == "good"
        return done("commit", "zweimal gemessen: davor grün, damit rot" if sure else
                    "bei der Kontrolle kam etwas anderes heraus, vielleicht ein Wackler",
                    repo=repo, sha=chain[hi], sure=sure)
    except Need as e:
        return "need", e.args[0], left[0]
