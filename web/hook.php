<?php
// Empfänger für die GitHub-Webhooks: merkt sich je Repo den letzten Push auf den
// Hauptbranch in pushes.json. Das Geheimnis liegt nur auf dem Server, in
// hook-secret.php daneben: <?php return "...";
const REPOS = ["uclibc-ng", "uclibc-ng-test", "uclibc-ng-ci", "toolchains", "uclibc-ng-qemu-imgs"];

function finish($code, $text) {
    http_response_code($code);
    header("Content-Type: text/plain; charset=utf-8");
    exit($text . "\n");
}

if ($_SERVER["REQUEST_METHOD"] !== "POST")
    finish(405, "nur POST");
$file = __DIR__ . "/hook-secret.php";
$secret = is_file($file) ? include $file : null;
if (!is_string($secret) || strlen($secret) < 32)
    finish(500, "hook-secret.php fehlt");
$body = file_get_contents("php://input");
$want = "sha256=" . hash_hmac("sha256", $body, $secret);
if (!hash_equals($want, $_SERVER["HTTP_X_HUB_SIGNATURE_256"] ?? ""))
    finish(403, "Signatur falsch");

$event = $_SERVER["HTTP_X_GITHUB_EVENT"] ?? "";
if ($event === "ping")
    finish(200, "pong");
if ($event !== "push")
    finish(202, "nichts zu tun");
$p = json_decode($body, true);
$repo = $p["repository"]["name"] ?? "";
$sha = $p["after"] ?? "";
if (($p["repository"]["owner"]["login"] ?? "") !== "lordrasmus" || !in_array($repo, REPOS, true)
        || !preg_match('/^[0-9a-f]{40}$/D', $sha))
    finish(400, "unbekanntes Repo oder kein Commit");
if (($p["ref"] ?? "") !== "refs/heads/" . $p["repository"]["default_branch"] || !empty($p["deleted"]))
    finish(202, "nicht der Hauptbranch");

// Zwei Pushes zugleich dürfen sich nicht überschreiben, und wer liest, soll nie
// eine halbe Datei sehen.
$out = __DIR__ . "/pushes.json";
$lock = fopen(__DIR__ . "/pushes.lock", "c");
if (!$lock || !flock($lock, LOCK_EX))
    finish(500, "Sperre geht nicht");
$all = is_file($out) ? json_decode(file_get_contents($out), true) : null;
$all = is_array($all) ? $all : [];
$all[$repo] = ["sha" => $sha, "at" => time()];
if (file_put_contents("$out.part", json_encode($all, JSON_PRETTY_PRINT) . "\n") === false
        || !rename("$out.part", $out))
    finish(500, "pushes.json nicht schreibbar");
finish(200, "$repo $sha");
