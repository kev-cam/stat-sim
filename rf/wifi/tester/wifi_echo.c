// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// wifi_echo.c -- returns the tester's packets, on Linux (see returned() in wifi_tester.py): "B<n>..." n times as "b<i>...",
// anything else as it is.      wifi_echo <interface> unicast|all        all: broadcasts too
#include <arpa/inet.h>
#include <net/if.h>
#include <netpacket/packet.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>

int main(int argc, char **argv)
{
    unsigned char b[4096];
    struct sockaddr_ll a = { .sll_family = AF_PACKET, .sll_protocol = htons(0x88B5) };
    if (argc < 3)
        return 2;
    a.sll_ifindex = if_nametoindex(argv[1]);
    const int s = socket(AF_PACKET, SOCK_DGRAM, htons(0x88B5)), all = !strcmp(argv[2], "all");
    if (s < 0 || !a.sll_ifindex || bind(s, (struct sockaddr *)&a, sizeof a)) {
        perror("wifi_echo");
        return 1;
    }
    for (;;) {
        struct sockaddr_ll from;
        socklen_t l = sizeof from;
        const ssize_t n = recvfrom(s, b, sizeof b, 0, (struct sockaddr *)&from, &l);
        if (n < 2 || !(from.sll_pkttype == PACKET_HOST || (all && from.sll_pkttype == PACKET_BROADCAST)))
            continue;
        const int many = b[0] == 'B' ? b[1] : 1, count = b[0] == 'B';
        for (int i = 0; i < many; i++) {
            if (count) {
                b[0] = 'b';
                b[1] = i;
            }
            if (sendto(s, b, n, 0, (struct sockaddr *)&from, l) < 0)
                perror("wifi_echo: send");
        }
    }
}
