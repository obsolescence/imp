/* A mail server for the NCP: the MAIL command of the File Transfer
   Protocol (RFC 385, RFC 542), as TENEX's SNDMSG and MAILER use it, on
   socket 3.  It knows nothing else of FTP: no files, no data
   connections.  Each message is appended to DIRECTORY/USER (mbox
   format, a "From " line before each), USER in lower case.

   Usage: ncp-mailsrv [-d directory] [-n hostname]

   One connection at a time; it serves until it is killed.  */

#include <stdio.h>
#include <errno.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <ctype.h>
#include <time.h>
#include <getopt.h>
#include "ncp.h"

#define FTP_SOCKET 3

static int connection;
static unsigned char inbuf[256];
static int inlen, inpos;

static int octet (void)
{
  if (inpos >= inlen) {
    int n = 250;
    if (ncp_read (connection, inbuf, &n) == -1 || n == 0)
      return -1;
    inlen = n;
    inpos = 0;
  }
  return inbuf[inpos++];
}

/* A line without its CR LF; Telnet commands and NUL are left out. */
static int get_line (char *line, int size)
{
  int c, n = 0;
  for (;;) {
    c = octet ();
    if (c == -1)
      return -1;
    if (c == 0377) {
      octet ();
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
  return n;
}

static void reply (const char *text)
{
  char line[1000];
  int n, length;
  snprintf (line, sizeof line, "%s\r\n", text);
  fprintf (stderr, "> %s\n", text);
  for (length = strlen (line), n = 0; length > 0; length -= n) {
    n = length;
    if (ncp_write (connection, line + strlen (line) - length, &n) == -1
        || n == 0)
      return;
  }
}

static int mail (const char *dir, const char *user, int host, FILE **f)
{
  char path[1000], name[100];
  time_t now = time (NULL);
  int i;
  for (i = 0; user[i] && i < sizeof name - 1; i++) {
    if (!isalnum ((unsigned char)user[i]) && user[i] != '-' && user[i] != '.')
      return -1;
    name[i] = tolower ((unsigned char)user[i]);
  }
  name[i] = 0;
  if (i == 0 || name[0] == '.')
    return -1;
  snprintf (path, sizeof path, "%s/%s", dir, name);
  *f = fopen (path, "a");
  if (*f == NULL)
    return -1;
  fprintf (*f, "From host-%03o %s", host, ctime (&now));
  return 0;
}

static void serve (const char *dir, const char *me, int host)
{
  char line[1000], text[1100];
  FILE *f;
  int n;

  snprintf (text, sizeof text, "300 %s mail server (linux-ncp), MAIL only.",
            me);
  reply (text);
  while (get_line (line, sizeof line) >= 0) {
    fprintf (stderr, "< %s\n", line);
    for (n = 0; line[n] && line[n] != ' '; n++)
      line[n] = toupper ((unsigned char)line[n]);
    if (strncmp (line, "USER", 4) == 0)
      reply ("330 User name accepted. Password, please.");
    else if (strncmp (line, "PASS", 4) == 0)
      reply ("230 Login completed.");
    else if (strncmp (line, "ACCT", 4) == 0)
      reply ("200 Account command accepted.");
    else if (strncmp (line, "NOOP", 4) == 0)
      reply ("200 NOOP command accepted.");
    else if (strncmp (line, "BYE", 3) == 0) {
      reply ("231 BYE command received.");
      return;
    } else if (strncmp (line, "MAIL ", 5) == 0) {
      if (mail (dir, line + 5, host, &f) == -1) {
        reply ("450 No such mailbox at this site.");
        continue;
      }
      reply ("350 Type mail, ended by a line with only a \".\"");
      while ((n = get_line (line, sizeof line)) >= 0) {
        if (strcmp (line, ".") == 0)
          break;
        if (strncmp (line, "From ", 5) == 0)
          fputc ('>', f);
        fprintf (f, "%s\n", line[0] == '.' ? line + 1 : line);
      }
      fprintf (f, "\n");
      fclose (f);
      if (n < 0)
        return;
      reply ("256 Mail completed successfully.");
    } else
      reply ("502 Only MAIL here.");
  }
}

int main (int argc, char **argv)
{
  const char *dir = ".", *me = "LINUX";
  int opt, size, host;

  while ((opt = getopt (argc, argv, "d:n:")) != -1) {
    switch (opt) {
    case 'd': dir = optarg; break;
    case 'n': me = optarg; break;
    default:
      fprintf (stderr, "Usage: %s [-d directory] [-n hostname]\n", argv[0]);
      exit (1);
    }
  }

  if (ncp_init (NULL) == -1) {
    fprintf (stderr, "NCP initialization error: %s.\n", strerror (errno));
    exit (1);
  }

  for (;;) {
    size = 8;
    if (ncp_listen (FTP_SOCKET, &size, &host, &connection) == -1) {
      fprintf (stderr, "NCP listen error.\n");
      exit (1);
    }
    fprintf (stderr, "Connection from host %03o.\n", host);
    inlen = inpos = 0;
    serve (dir, me, host);
    ncp_close (connection);
  }
}
