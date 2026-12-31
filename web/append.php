<?php
// Hängt einen Abschnitt an ein Log der CI an (logpump.py):
//   POST append.php?name=<log>&offset=<n>, Daten im Rumpf,
//   X-Key: HMAC-SHA256 mit dem Upload-Schlüssel über "name\noffset\n" + Daten
// Was ab offset schon da ist, wird ersetzt; ein wiederholter Versuch schadet
// also nicht. Fehlt etwas davor, kommt 409 und der Sender fängt vorn an.
function done($code, $text) { http_response_code($code); header('Content-Type: text/plain'); exit($text . "\n"); }

if ($_SERVER['REQUEST_METHOD'] !== 'POST') done(405, 'nur POST');
$name = $_GET['name'] ?? '';
$offset = $_GET['offset'] ?? '';
if (!is_string($name) || !preg_match('/\A[0-9]{2}-[A-Za-z0-9][A-Za-z0-9._-]*\.log\z/', $name)
    || !is_string($offset) || !preg_match('/\A[0-9]{1,10}\z/', $offset)) done(400, 'name oder offset');
// Der Schlüssel steht nur an einer Stelle, in der index.php darüber.
if (!preg_match('/uploadKey = "([^"]{32,})";/', file_get_contents(__DIR__ . '/../index.php'), $m)) done(500, 'Schlüssel');
$data = file_get_contents('php://input');
if (!hash_equals(hash_hmac('sha256', "$name\n$offset\n" . $data, $m[1]), $_SERVER['HTTP_X_KEY'] ?? '')) done(403, 'X-Key');

$f = fopen(__DIR__ . '/' . $name, 'cb');
if (!$f || !flock($f, LOCK_EX)) done(500, 'öffnen');
if (fstat($f)['size'] < (int)$offset) done(409, 'Lücke');
if (!ftruncate($f, (int)$offset) || fseek($f, (int)$offset) !== 0
    || fwrite($f, $data) !== strlen($data) || !fclose($f)) done(500, 'schreiben');
done(200, 'ok');
