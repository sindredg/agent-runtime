#!/usr/bin/perl
# Calls one of the runtime's tools from the coding agent's shell.
#
#   perl runtime-tool.pl <name> < input.json   one call, the input on stdin
#   perl runtime-tool.pl list                  the tools, as JSON
#
# The worker's address and the claim's token come from ANTHROPIC_BASE_URL and
# ANTHROPIC_API_KEY, as for the model calls. Prints the call's result. Exits
# 0 for a result, 1 for an error result, and 2 for anything else, with the
# status on stderr. Gives up after 110 s, under the Bash tool's 120 s.
# perl-base only: the input and the output are passed on as bytes.
use strict;
use warnings;
use IO::Socket::INET;

my $LIMIT = 110;
my $ROUTE = '/v1/runtime/tools';
# The route's largest input, in bytes: a larger one is not sent.
my $MAX_INPUT = 64 * 1024;

sub give_up {
    my ($text) = @_;
    print {*STDERR} "runtime-tool: $text\n";
    exit 2;
}

# A JSON string's text, with its escapes, as UTF-8 bytes.
sub unescaped {
    my ($text) = @_;
    my %simple = (
        q{"} => q{"}, q{\\} => q{\\}, q{/} => q{/},
        b => "\b", f => "\f", n => "\n", r => "\r", t => "\t",
    );
    $text =~ s{
        \\u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})
        | \\u([0-9a-fA-F]{4})
        | \\(["\\/bfnrt])
    }{
        defined $1 ? chr(0x10000 + ((hex($1) - 0xD800) << 10) + (hex($2) - 0xDC00))
        : defined $3 ? chr(hex $3)
        : $simple{$4}
    }gex;
    utf8::encode($text);
    return $text;
}

my $name = shift @ARGV;
if (!defined $name || @ARGV) {
    give_up('usage: perl runtime-tool.pl <name> < input.json, or perl runtime-tool.pl list');
}
my $list = $name eq 'list';
if (!$list && $name !~ /\A[a-z][a-z0-9_]{0,63}\z/) {
    give_up('a tool name is a lower-case letter, then lower-case letters, digits and underscores');
}
my ($host, $port) = ($ENV{ANTHROPIC_BASE_URL} // q{}) =~ m{\Ahttp://([A-Za-z0-9.-]+):([0-9]{1,5})/?\z}
    or give_up('ANTHROPIC_BASE_URL is not http://<host>:<port>');
my $token = $ENV{ANTHROPIC_API_KEY} // q{};
if ($token !~ /\A[\x21-\x7e]+\z/) {
    give_up('ANTHROPIC_API_KEY is not set');
}

# A route that refuses before it reads the body closes the connection: the
# send fails with EPIPE, and the answer it sent first is still read.
local $SIG{PIPE} = 'IGNORE';
local $SIG{ALRM} = sub { give_up("no answer within $LIMIT s") };
alarm $LIMIT;

my $body = q{};
if (!$list) {
    binmode STDIN;
    local $/ = undef;
    $body = <STDIN> // q{};
    if (length($body) > $MAX_INPUT) {
        give_up("the input is over 64 KiB ($MAX_INPUT bytes): not sent");
    }
}

my $socket = IO::Socket::INET->new(
    PeerAddr => $host,
    PeerPort => $port,
    Proto    => 'tcp',
    Timeout  => 10,
) or give_up("cannot connect to $host:$port");
binmode $socket;
my $request = $list ? "GET $ROUTE HTTP/1.1\r\n" : "POST $ROUTE/$name HTTP/1.1\r\n";
$request .= "Host: $host:$port\r\nAuthorization: Bearer $token\r\nConnection: close\r\n";
if (!$list) {
    $request .= "Content-Type: application/json\r\nContent-Length: " . length($body) . "\r\n";
}
my $sent = print {$socket} "$request\r\n$body";

my $answer = do { local $/ = undef; <$socket> };
close $socket;
if (!defined $answer || $answer !~ m{\AHTTP/1\.[01] ([0-9]{3})[^\r\n]*\r\n(.*?)\r\n\r\n(.*)\z}s) {
    give_up($sent ? 'the connection closed without an answer' : 'cannot send the request');
}
my ($status, $head, $content) = ($1, $2, $3);
if ($head =~ /^content-length:\s*([0-9]+)\s*$/im) {
    my $length = $1;
    give_up('the answer was cut short') if length($content) < $length;
    $content = substr $content, 0, $length;
}
binmode STDOUT;
if ($status ne '200') {
    my $text = $content =~ /"message":\s*"((?:[^"\\]|\\.)*)"/s ? unescaped($1) : 'no message';
    give_up("status $status: $text");
}
if ($list) {
    print "$content\n";
    exit 0;
}
if ($content !~ /\A\{"content":\s*"((?:[^"\\]|\\.)*)",\s*"is_error":\s*(true|false)\}\z/s) {
    give_up('the answer is not a result');
}
my ($text, $is_error) = (unescaped($1), $2);
print $text;
print "\n" if $text !~ /\n\z/;
exit($is_error eq 'true' ? 1 : 0);
