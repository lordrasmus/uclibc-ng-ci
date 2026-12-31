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
    die Historie umgeschrieben wurde. commits(repo, None, m) liefert dasselbe
    für den Zweig, den der Merge m hereinbringt, oder None, wenn m keiner ist.

    Liefert ("need", Messung, Zahl der noch möglichen Commits) oder
    ("done", Ergebnis)."""
    left = [None]

    def ask(u, t, nr=0):
        if (u, t, nr) not in seen:
            raise Need((u, t, nr))
        return seen[u, t, nr]

    def done(kind, text, **more):
        return "done", {"kind": kind, "text": text, **more}

    def search(base, chain):
        """(letzter grüner, erster roter) oder die Verdächtigen, wenn die
        Commits dazwischen nicht bauen. base ist grün, chain[-1] rot."""
        lo, hi = -1, len(chain) - 1
        while hi - lo > 1:
            left[0] = hi - lo
            mid = (lo + hi) // 2
            for i in sorted(range(lo + 1, hi), key=lambda i: abs(i - mid)):
                got = ask(*pair(chain[i]))
                if got != "skip":
                    break
            else:
                return None, chain[lo + 1:hi + 1]
            if got == "bad":
                hi = i
            else:
                lo = i
        left[0] = 1
        return (chain[lo] if lo >= 0 else base), chain[hi]

    try:
        # Erst das letzte grüne Paar mit der heutigen Umgebung: ist es jetzt
        # auch rot, liegt es an Toolchain, Kernel-Image oder der CI selbst.
        first = ask(*good)
        if first == "bad":
            return done("env", "auch der letzte grüne Stand ist jetzt rot, also liegt es nicht am "
                               "Code: Config, Toolchain, Kernel-Image, CI oder ein Wackler")
        if first == "skip":
            return done("unknown", "der letzte grüne Stand lässt sich nicht mehr messen")
        (gu, gt), (bu, bt) = good, bad
        if good == bad:
            return done("flaky", "mit denselben Commits mal grün, mal rot")
        both = False
        if gu != bu and gt != bt:
            # Beide Repos haben sich geändert: uClibc neu, Testsuite alt
            cross = ask(bu, gt)
            if cross == "bad":
                bt = gt
            else:
                other = ask(gu, bt)
                if cross == other == "skip":
                    return done("unknown", "gemischte Stände der beiden Repos bauen nicht")
                if cross == "good":
                    both = other == "good"      # einzeln grün, nur zusammen rot
                    gu = bu
                elif other == "bad":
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
        note = "nur zusammen mit dem neueren Stand des anderen Repos" if both else ""
        while True:
            before, culprit = search(base, chain)
            if before is None:
                return done("unknown", f"einer von {len(culprit)} Commits, die dazwischen bauen nicht",
                            repo=repo, suspects=culprit)
            # Ein Merge: im hereingeholten Zweig weitersuchen
            inner = commits(repo, None, culprit)
            if not inner or not inner[1]:
                break
            ends = ask(*pair(inner[1][-1])), ask(*pair(inner[0]))
            if "skip" in ends:
                note = "ein Merge, dessen Zweig allein nicht baut"
                break
            if ends != ("bad", "good"):
                note = "erst durch den Merge, nicht durch einen einzelnen Commit des Zweigs"
                break
            base, chain = inner
        again = ask(*pair(culprit), 1), ask(*pair(before), 1)
        if "skip" in again:
            return done("unknown", "die Kontrolle ließ sich nicht messen", repo=repo,
                        suspects=[culprit])
        if again[0] != "bad":
            return done("flaky", "bei der Kontrolle war derselbe Commit grün", repo=repo)
        if again[1] != "good":
            return done("flaky", "bei der Kontrolle war auch der Commit davor rot", repo=repo)
        return done("commit", note, repo=repo, sha=culprit, before=before)
    except Need as e:
        return "need", e.args[0], left[0]
