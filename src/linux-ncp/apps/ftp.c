/* FTP user for the NCP: the File Transfer Protocol of RFC 354 and
   RFC 542, as the TENEX FTP server (FTPSRV 1.43, 1975) and its peers
   speak it.

   The control connection is a Telnet connection made by ICP to the
   server's socket 3.  The server opens each data connection itself: from
   its socket S+2 or S+3 (it tells S+n with a "255 SOCK n" reply) to the
   user's U+5 (the user sends, STOR) or U+4 (the user receives, RETR,
   LIST), U being the user's ICP socket; byte size 8, unless BYTE says
   otherwise.  A transfer in stream mode ends when the sender closes the
   connection.  Replies are three digits and a text: 0xx and 1xx are
   comments, 2xx success (250 a transfer starts, 252 it is completed, 255
   the server's socket), 3xx more is needed (330 password, 331 account,
   350 mail text), 4xx failure, 5xx a bad command.

   Commands are read from standard input, one per line:
     user NAME, pass PASSWORD, acct ACCOUNT, login NAME PASSWORD [ACCOUNT]
     get REMOTE [LOCAL], put LOCAL [REMOTE], append LOCAL REMOTE
     dir [NAME] (LIST), ls [NAME] (NLST), delete NAME, rename OLD NEW,
     cwd DIRECTORY, type a|i|l, byte 8|32|36, mail USER (the text follows
     on the next lines, ended by a line with only a "."), quote COMMAND,
     help, bye (or quit, or end of input).
   Text (type a) goes as NVT ASCII: a line ends with CR LF on the net
   and with LF in the local file.  Other types and byte sizes are kept
   as they come off the net: with byte 36, 9 octets for two words.  */

#include <stdio.h>
#include <errno.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <signal.h>
#include <ctype.h>
#include <getopt.h>
#include "ncp.h"

#define FTP_SOCKET 3

static int host;
static int control;           // The Telnet connection.
static unsigned user_socket;  // U.
static int verbose = 0;
static int timeout = 300;     // Seconds for one reply or transfer.
static int ascii = 1;         // TYPE A, else image or local.
static int byte_size = 8;     // BYTE.
static int failures = 0;

static unsigned char inbuf[256];
static int inlen = 0, inpos = 0;

static void alarm_handler (int sig)
{
  fprintf (stderr, "ftp: timed out.\n");
  exit (2);
}

static void arm (void)
{
  alarm (timeout);
}

/* Read one octet from the control connection, -1 at its end. */
static int control_octet (void)
{
  if (inpos >= inlen) {
    int n = 250;
    if (ncp_read (control, inbuf, &n) == -1) {
      fprintf (stderr, "ftp: NCP read error.\n");
      exit (1);
    }
    if (n == 0)
      return -1;
    inlen = n;
    inpos = 0;
  }
  return inbuf[inpos++];
}

/* A line from the server, without its CR LF; NUL and Telnet commands
   (IAC and the octet after it) are left out.  0 at the end. */
static int control_line (char *line, int size)
{
  int c, n = 0;
  for (;;) {
    c = control_octet ();
    if (c == -1)
      return n > 0;
    if (c == 0377) {
      control_octet ();
      continue;
    }
    if (c == 0 || c == 015)
      continue;
    if (c == 012)
      break;
    if (n < size - 1)
      line[n++] = c;
  }
  line[n] = 0;
  return 1;
}

static int reply_code (const char *line)
{
  if (isdigit ((unsigned char)line[0]) && isdigit ((unsigned char)line[1])
      && isdigit ((unsigned char)line[2])
      && (line[3] == ' ' || line[3] == 0))
    return (line[0] - '0') * 100 + (line[1] - '0') * 10 + (line[2] - '0');
  return -1;
}

/* Read replies up to one that ends the command or starts a transfer:
   2xx (but not 255), 3xx, 4xx, 5xx, 9xx.  The others are comments; a
   text line without a code continues the reply before it. */
static int get_reply (void)
{
  char line[1000];
  int code;
  arm ();
  for (;;) {
    if (!control_line (line, sizeof line)) {
      printf ("ftp: the server closed the connection.\n");
      fflush (stdout);
      return -1;
    }
    printf ("< %s\n", line);
    fflush (stdout);
    code = reply_code (line);
    if (code < 200 || code == 255)
      continue;
    alarm (0);
    return code;
  }
}

static void control_write (const char *data, int length)
{
  int n;
  while (length > 0) {
    n = length;
    if (ncp_write (control, (void *)data, &n) == -1 || n == 0) {
      fprintf (stderr, "ftp: NCP write error.\n");
      exit (1);
    }
    data += n;
    length -= n;
  }
}

static void command (const char *cmd, const char *arg)
{
  char line[1000];
  snprintf (line, sizeof line - 2, "%s%s%s", cmd,
            arg != NULL && *arg ? " " : "", arg != NULL ? arg : "");
  if (strcmp (cmd, "PASS") == 0)
    printf ("> PASS ....\n");
  else
    printf ("> %s\n", line);
  fflush (stdout);
  strcat (line, "\r\n");
  control_write (line, strlen (line));
}

/* A command with a plain answer.  True if it was a success. */
static int simple (const char *cmd, const char *arg)
{
  int code;
  command (cmd, arg);
  code = get_reply ();
  return code >= 200 && code < 400;
}

/* Wait for the data connection the server is going to open. */
static int data_connection (int send)
{
  int connection;
  if (ncp_simplex (host, user_socket + (send ? 5 : 4), 0, byte_size,
                   &connection) == -1) {
    fprintf (stderr, "ftp: NCP simplex error.\n");
    exit (1);
  }
  return connection;
}

/* Receive into file f until the server closes.  Returns octets. */
static long receive (int connection, FILE *f)
{
  unsigned char data[256];
  int n, i, cr = 0;
  long total = 0;
  for (;;) {
    arm ();
    n = 250;
    if (ncp_read (connection, data, &n) == -1) {
      fprintf (stderr, "ftp: NCP read error.\n");
      exit (1);
    }
    if (n == 0)
      break;
    total += n;
    if (!ascii || byte_size != 8) {
      fwrite (data, 1, n, f);
      continue;
    }
    for (i = 0; i < n; i++) {
      if (cr && data[i] != 012)
        putc (015, f);
      cr = 0;
      if (data[i] == 015)
        cr = 1;
      else if (data[i] != 0)
        putc (data[i], f);
    }
  }
  if (cr)
    putc (015, f);
  alarm (0);
  fflush (f);
  return total;
}

static void data_write (int connection, unsigned char *data, int length)
{
  int n;
  while (length > 0) {
    arm ();
    n = length;
    if (ncp_write (connection, data, &n) == -1) {
      fprintf (stderr, "ftp: NCP write error.\n");
      exit (1);
    }
    if (n == 0) {
      fprintf (stderr, "ftp: data connection closed.\n");
      return;
    }
    data += n;
    length -= n;
  }
  alarm (0);
}

/* Send file f.  Returns octets from the file. */
static long transmit (int connection, FILE *f)
{
  unsigned char in[200], out[420];
  int n, i, m;
  long total = 0;
  static int last = 0;
  /* 198 octets: whole bytes of 8, 32 and 36 bits (9 octets, two words). */
  while ((n = fread (in, 1, ascii && byte_size == 8 ? sizeof in : 198, f)) > 0) {
    total += n;
    if (!ascii || byte_size != 8) {
      data_write (connection, in, n);
      continue;
    }
    for (i = m = 0; i < n; i++) {
      if (in[i] == 012 && last != 015)
        out[m++] = 015;
      out[m++] = in[i];
      last = in[i];
    }
    data_write (connection, out, m);
  }
  last = 0;
  return total;
}

/* RETR, LIST, NLST into a file; STOR, APPE from one. */
static void transfer (const char *cmd, const char *arg, const char *local,
                      int send)
{
  FILE *f;
  int connection, code;
  long n;

  if (send) {
    f = fopen (local, "rb");
    if (f == NULL) {
      printf ("ftp: %s: %s\n", local, strerror (errno));
      failures++;
      return;
    }
  } else if (local == NULL)
    f = stdout;
  else {
    f = fopen (local, "wb");
    if (f == NULL) {
      printf ("ftp: %s: %s\n", local, strerror (errno));
      failures++;
      return;
    }
  }

  connection = data_connection (send);
  command (cmd, arg);
  code = get_reply ();
  if (code != 250) {
    ncp_close (connection);
    if (f != stdout)
      fclose (f);
    failures++;
    return;
  }
  if (send)
    n = transmit (connection, f);
  else
    n = receive (connection, f);
  ncp_close (connection);
  if (f != stdout)
    fclose (f);
  code = get_reply ();
  if (code >= 200 && code < 300)
    printf ("ftp: %ld octets %s.\n", n, send ? "sent" : "received");
  else
    failures++;
  fflush (stdout);
}

/* MAIL: the text from standard input, up to a line with only ".". */
static void mail (const char *user)
{
  char line[1000];
  int code, n;
  command ("MAIL", user);
  code = get_reply ();
  if (code != 350) {
    failures++;
    while (fgets (line, sizeof line, stdin) != NULL)
      if (strcmp (line, ".\n") == 0)
        break;
    return;
  }
  for (;;) {
    if (fgets (line, sizeof line - 2, stdin) == NULL)
      strcpy (line, ".\n");
    n = strlen (line);
    if (n > 0 && line[n - 1] == '\n')
      line[--n] = 0;
    strcat (line, "\r\n");
    control_write (line, strlen (line));
    if (strcmp (line, ".\r\n") == 0)
      break;
  }
  code = get_reply ();
  if (code < 200 || code >= 300)
    failures++;
}

static void upcase (char *s)
{
  for (; *s; s++)
    *s = toupper ((unsigned char)*s);
}

static void usage (const char *argv0)
{
  fprintf (stderr, "Usage: %s [-v] [-t seconds] host\n", argv0);
  exit (1);
}

int main (int argc, char **argv)
{
  char line[1000], *word[4];
  unsigned rl, rr, sl, sr;
  int opt, size, n, code, tries;

  while ((opt = getopt (argc, argv, "vt:")) != -1) {
    switch (opt) {
    case 'v': verbose = 1; break;
    case 't': timeout = atoi (optarg); break;
    default: usage (argv[0]);
    }
  }
  if (optind != argc - 1)
    usage (argv[0]);
  host = atoi (argv[optind]);

  if (ncp_init (NULL) == -1) {
    fprintf (stderr, "NCP initialization error: %s.\n", strerror (errno));
    if (errno == ECONNREFUSED)
      fprintf (stderr, "Is the NCP server started?\n");
    else if (errno == EFAULT)
      fprintf (stderr, "Is the NCP environment variable set?\n");
    exit (1);
  }
  signal (SIGALRM, alarm_handler);

  printf ("FTP to host %03o.\n", host);
  fflush (stdout);
  /* Now and then (seen on System C, not understood) the server closes
     the new Telnet connection without a greeting; the next try works. */
  for (tries = 1; ; tries++) {
    arm ();
    size = 8;
    switch (ncp_open (host, FTP_SOCKET, &size, &control)) {
    case 0:
      break;
    case -2:
      fprintf (stderr, "Open refused.\n");
      exit (1);
    default:
      fprintf (stderr, "NCP open error.\n");
      exit (1);
    }
    if (ncp_sockets (control, &rl, &rr, &sl, &sr) == -1) {
      fprintf (stderr, "NCP sockets error.\n");
      exit (1);
    }
    user_socket = rl - 2;
    if (verbose)
      printf ("ftp: Telnet connection %u:%u, %u:%u; data socket %u.\n",
              rl, rr, sl, sr, user_socket + 4);
    inlen = inpos = 0;
    code = get_reply ();
    if (code == 300)
      break;
    ncp_close (control);
    if (code != -1 || tries == 3)
      exit (1);
    printf ("ftp: trying again.\n");
    fflush (stdout);
    sleep (5);
  }

  for (;;) {
    if (isatty (0)) {
      printf ("ftp> ");
      fflush (stdout);
    }
    if (fgets (line, sizeof line, stdin) == NULL) {
      if (isatty (0))
        printf ("\n");
      break;
    }
    n = strlen (line);
    while (n > 0 && (line[n - 1] == '\n' || line[n - 1] == '\r'))
      line[--n] = 0;
    memset (word, 0, sizeof word);
    {
      char *p = line;
      int k;
      for (k = 0; k < 4; k++) {
        while (*p == ' ' || *p == '\t')
          p++;
        if (*p == 0)
          break;
        word[k] = p;
        if (k == 3 && strcmp (word[0], "quote") != 0)
          break;
        while (*p && *p != ' ' && *p != '\t')
          p++;
        if (*p)
          *p++ = 0;
        if (k == 0 && strcmp (word[0], "quote") == 0) {
          while (*p == ' ' || *p == '\t')
            p++;
          word[1] = *p ? p : NULL;
          break;
        }
      }
    }
    if (word[0] == NULL || word[0][0] == '#')
      continue;

    if (strcmp (word[0], "user") == 0 && word[1])
      simple ("USER", word[1]);
    else if (strcmp (word[0], "pass") == 0 && word[1])
      simple ("PASS", word[1]);
    else if (strcmp (word[0], "acct") == 0 && word[1])
      simple ("ACCT", word[1]);
    else if (strcmp (word[0], "login") == 0 && word[2]) {
      command ("USER", word[1]);
      code = get_reply ();
      if (code == 330) {
        command ("PASS", word[2]);
        code = get_reply ();
      }
      if (code == 331 || (word[3] && code >= 200 && code < 300)) {
        command ("ACCT", word[3] ? word[3] : "1");
        code = get_reply ();
      }
      if (code < 200 || code >= 300)
        failures++;
    } else if (strcmp (word[0], "get") == 0 && word[1])
      transfer ("RETR", word[1], word[2] ? word[2] : word[1], 0);
    else if (strcmp (word[0], "put") == 0 && word[1])
      transfer ("STOR", word[2] ? word[2] : word[1], word[1], 1);
    else if (strcmp (word[0], "append") == 0 && word[2])
      transfer ("APPE", word[2], word[1], 1);
    else if (strcmp (word[0], "dir") == 0)
      transfer ("LIST", word[1], NULL, 0);
    else if (strcmp (word[0], "ls") == 0)
      transfer ("NLST", word[1], NULL, 0);
    else if (strcmp (word[0], "delete") == 0 && word[1]) {
      if (!simple ("DELE", word[1]))
        failures++;
    } else if (strcmp (word[0], "rename") == 0 && word[2]) {
      if (!simple ("RNFR", word[1]) || !simple ("RNTO", word[2]))
        failures++;
    } else if (strcmp (word[0], "cwd") == 0 && word[1]) {
      if (!simple ("CWD", word[1]))
        failures++;
    } else if (strcmp (word[0], "type") == 0 && word[1]) {
      upcase (word[1]);
      if (simple ("TYPE", word[1]))
        ascii = word[1][0] == 'A';
      else
        failures++;
    } else if (strcmp (word[0], "byte") == 0 && word[1]) {
      if (simple ("BYTE", word[1]))
        byte_size = atoi (word[1]);
      else
        failures++;
    } else if (strcmp (word[0], "mail") == 0 && word[1])
      mail (word[1]);
    else if (strcmp (word[0], "quote") == 0 && word[1]) {
      command (word[1], NULL);
      get_reply ();
    } else if (strcmp (word[0], "help") == 0) {
      command ("HELP", word[1]);
      get_reply ();
    } else if (strcmp (word[0], "bye") == 0 || strcmp (word[0], "quit") == 0)
      break;
    else {
      printf ("ftp: what is \"%s\"?  user pass acct login get put append dir "
              "ls delete rename cwd type byte mail quote help bye\n", word[0]);
      failures++;
    }
    fflush (stdout);
  }

  command ("BYE", NULL);
  get_reply ();
  ncp_close (control);
  return failures ? 1 : 0;
}
