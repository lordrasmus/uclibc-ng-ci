<?php
// Stehende Verbindung für den Dienst (pushes.py):
//   GET wait.php?known=<Kennung>, X-Key: HMAC-SHA256 mit dem Upload-Schlüssel über "wait\nknown"
// Antwortet, sobald pushes.json (hook.php) nicht mehr der Kennung entspricht,
// spätestens nach 50 s. Nur mit Schlüssel, sonst könnte jeder mit ein paar
// Anfragen alle PHP-Prozesse der Domain belegen.
function done($code, $text) { http_response_code($code); header('Content-Type: application/json'); exit($text . "\n"); }

$known = $_GET['known'] ?? '';
if (!is_string($known) || !preg_match('/\A[0-9a-f]{0,40}\z/', $known)) done(400, '"known"');
// Der Schlüssel steht nur an einer Stelle, in der index.php darüber.
if (!preg_match('/uploadKey = "([^"]{32,})";/', file_get_contents(__DIR__ . '/../index.php'), $m)) done(500, '"Schlüssel"');
if (!hash_equals(hash_hmac('sha256', "wait\n$known", $m[1]), $_SERVER['HTTP_X_KEY'] ?? '')) done(403, '"X-Key"');

$end = microtime(true) + 50;
do {
    $text = @file_get_contents(__DIR__ . '/pushes.json') ?: '{}';
    $now = sha1($text);
    if ($now !== $known) break;
    usleep(200000);
} while (microtime(true) < $end);
done(200, json_encode(['known' => $now, 'pushes' => json_decode($text)]));
