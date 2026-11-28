#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define WIDTH 1920
#define HEIGHT 1080
#define FRAME_SIZE (WIDTH * HEIGHT * 3 / 2)
#define DEFAULT_PORT 27185

static volatile sig_atomic_t keep_running = 1;

static void handle_sig(int sig) {
    (void)sig;
    keep_running = 0;
}

static uint64_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000ULL);
}

/* Minimal 5x7 uppercase bitmap font for clean standby banner */
static uint8_t font5x7(char c, int row) {
    static const struct { char ch; uint8_t rows[7]; } glyphs[] = {
        {'A', {0x0E,0x11,0x11,0x1F,0x11,0x11,0x11}},
        {'B', {0x1E,0x11,0x11,0x1E,0x11,0x11,0x1E}},
        {'C', {0x0E,0x11,0x10,0x10,0x10,0x11,0x0E}},
        {'D', {0x1C,0x12,0x11,0x11,0x11,0x12,0x1C}},
        {'E', {0x1F,0x10,0x10,0x1E,0x10,0x10,0x1F}},
        {'F', {0x1F,0x10,0x10,0x1E,0x10,0x10,0x10}},
        {'G', {0x0E,0x11,0x10,0x17,0x11,0x11,0x0F}},
        {'H', {0x11,0x11,0x11,0x1F,0x11,0x11,0x11}},
        {'I', {0x0E,0x04,0x04,0x04,0x04,0x04,0x0E}},
        {'K', {0x11,0x12,0x14,0x18,0x14,0x12,0x11}},
        {'L', {0x10,0x10,0x10,0x10,0x10,0x10,0x1F}},
        {'M', {0x11,0x1B,0x15,0x15,0x11,0x11,0x11}},
        {'N', {0x11,0x19,0x15,0x13,0x11,0x11,0x11}},
        {'O', {0x0E,0x11,0x11,0x11,0x11,0x11,0x0E}},
        {'P', {0x1E,0x11,0x11,0x1E,0x10,0x10,0x10}},
        {'R', {0x1E,0x11,0x11,0x1E,0x14,0x12,0x11}},
        {'S', {0x0F,0x10,0x10,0x0E,0x01,0x01,0x1E}},
        {'T', {0x1F,0x04,0x04,0x04,0x04,0x04,0x04}},
        {'U', {0x11,0x11,0x11,0x11,0x11,0x11,0x0E}},
        {'V', {0x11,0x11,0x11,0x11,0x11,0x0A,0x04}},
        {'W', {0x11,0x11,0x11,0x15,0x15,0x1B,0x11}},
        {'Y', {0x11,0x11,0x0A,0x04,0x04,0x04,0x04}},
        {'-', {0x00,0x00,0x00,0x1F,0x00,0x00,0x00}},
        {':', {0x00,0x04,0x00,0x00,0x00,0x04,0x00}},
        {' ', {0x00,0x00,0x00,0x00,0x00,0x00,0x00}},
    };
    for (size_t i = 0; i < sizeof(glyphs)/sizeof(glyphs[0]); i++) {
        if (glyphs[i].ch == c) return glyphs[i].rows[row];
    }
    return 0;
}

static void draw_text_yuv(uint8_t *yuv, const char *text, int cy, int scale, uint8_t y_val) {
    int len = (int)strlen(text);
    int total_w = len * 6 * scale;
    int start_x = (WIDTH - total_w) / 2;

    for (int i = 0; i < len; i++) {
        int gx = start_x + i * 6 * scale;
        for (int r = 0; r < 7; r++) {
            uint8_t bits = font5x7(text[i], r);
            for (int c = 0; c < 5; c++) {
                if (bits & (1 << (4 - c))) {
                    for (int sy = 0; sy < scale; sy++) {
                        int py = cy + r * scale + sy;
                        if (py < 0 || py >= HEIGHT) continue;
                        for (int sx = 0; sx < scale; sx++) {
                            int px = gx + c * scale + sx;
                            if (px < 0 || px >= WIDTH) continue;
                            yuv[py * WIDTH + px] = y_val;
                        }
                    }
                }
            }
        }
    }
}

static void build_standby_frame(uint8_t *yuv) {
    size_t y_size = WIDTH * HEIGHT;
    size_t uv_size = y_size / 4;

    /* Dark slate background (Y=24, U=132, V=124) */
    memset(yuv, 24, y_size);
    memset(yuv + y_size, 132, uv_size);
    memset(yuv + y_size + uv_size, 124, uv_size);

    /* Subtle card box in the middle */
    int bx0 = (WIDTH - 860) / 2, bx1 = (WIDTH + 860) / 2;
    int by0 = (HEIGHT - 220) / 2, by1 = (HEIGHT + 220) / 2;
    for (int y = by0; y < by1; y++) {
        memset(yuv + y * WIDTH + bx0, 36, (size_t)(bx1 - bx0));
    }
    /* Accent bar at top of card (emerald green Y=145, U=95, V=85) */
    for (int y = by0; y < by0 + 6; y++) {
        memset(yuv + y * WIDTH + bx0, 145, (size_t)(bx1 - bx0));
    }
    for (int y = by0 / 2; y < (by0 + 6) / 2; y++) {
        memset(yuv + y_size + y * (WIDTH / 2) + bx0 / 2, 95, (size_t)((bx1 - bx0) / 2));
        memset(yuv + y_size + uv_size + y * (WIDTH / 2) + bx0 / 2, 85, (size_t)((bx1 - bx0) / 2));
    }

    draw_text_yuv(yuv, "POCKETCAM WEBCAM", HEIGHT / 2 - 48, 6, 235);
    draw_text_yuv(yuv, "WAITING FOR USB OR WIFI STREAM", HEIGHT / 2 + 24, 3, 165);
}

static int open_v4l2_sink(const char *dev_path) {
    int fd = open(dev_path, O_RDWR);
    if (fd < 0) {
        perror("open v4l2 device");
        return -1;
    }

    struct v4l2_format fmt;
    memset(&fmt, 0, sizeof(fmt));
    fmt.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
    fmt.fmt.pix.width = WIDTH;
    fmt.fmt.pix.height = HEIGHT;
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_YUV420;
    fmt.fmt.pix.sizeimage = FRAME_SIZE;
    fmt.fmt.pix.field = V4L2_FIELD_NONE;
    fmt.fmt.pix.colorspace = V4L2_COLORSPACE_SRGB;

    if (ioctl(fd, VIDIOC_S_FMT, &fmt) < 0) {
        perror("VIDIOC_S_FMT");
        close(fd);
        return -1;
    }

    struct v4l2_streamparm parm;
    memset(&parm, 0, sizeof(parm));
    parm.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
    parm.parm.output.timeperframe.numerator = 1;
    parm.parm.output.timeperframe.denominator = 30;
    ioctl(fd, VIDIOC_S_PARM, &parm);

    return fd;
}

static int create_local_server(int port) {
    int s = socket(AF_INET, SOCK_STREAM, 0);
    if (s < 0) {
        perror("socket");
        return -1;
    }
    int opt = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);

    if (bind(s, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(s);
        return -1;
    }
    if (listen(s, 4) < 0) {
        perror("listen");
        close(s);
        return -1;
    }
    return s;
}

static int write_full(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        off += (size_t)n;
    }
    return 0;
}

int main(int argc, char **argv) {
    const char *v4l2_dev = (argc > 1) ? argv[1] : "/dev/video10";
    int port = (argc > 2) ? atoi(argv[2]) : DEFAULT_PORT;

    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);
    signal(SIGPIPE, SIG_IGN);

    int vfd = open_v4l2_sink(v4l2_dev);
    if (vfd < 0) {
        fprintf(stderr, "Failed to open %s\n", v4l2_dev);
        return 1;
    }

    int srv = create_local_server(port);
    if (srv < 0) {
        close(vfd);
        return 1;
    }

    uint8_t *standby_frame = malloc(FRAME_SIZE);
    uint8_t *live_frame = malloc(FRAME_SIZE);
    uint8_t *recv_buf = malloc(FRAME_SIZE);
    if (!standby_frame || !live_frame || !recv_buf) {
        fprintf(stderr, "Out of memory\n");
        return 1;
    }

    build_standby_frame(standby_frame);
    memcpy(live_frame, standby_frame, FRAME_SIZE);

    /* Push initial frame immediately so V4L2 consumers see valid format */
    write_full(vfd, standby_frame, FRAME_SIZE);
    printf("pocketcam_bridge active on %s (listening 127.0.0.1:%d)\n", v4l2_dev, port);
    fflush(stdout);

    #define MAX_CLIENTS 4
    struct {
        int fd;
        uint8_t *buf;
        size_t fill;
    } clients[MAX_CLIENTS];
    for (int i = 0; i < MAX_CLIENTS; i++) {
        clients[i].fd = -1;
        clients[i].buf = NULL;
        clients[i].fill = 0;
    }
    free(recv_buf);
    recv_buf = NULL;

    int has_live_ever = 0;
    uint64_t last_live_ms = 0;

    while (keep_running) {
        struct pollfd pfds[1 + MAX_CLIENTS];
        int map_idx[1 + MAX_CLIENTS];
        int nfds = 0;

        pfds[nfds].fd = srv;
        pfds[nfds].events = POLLIN;
        map_idx[nfds] = -1;
        nfds++;

        int any_client = 0;
        for (int i = 0; i < MAX_CLIENTS; i++) {
            if (clients[i].fd >= 0) {
                pfds[nfds].fd = clients[i].fd;
                pfds[nfds].events = POLLIN;
                map_idx[nfds] = i;
                nfds++;
                any_client = 1;
            }
        }

        int timeout_ms = any_client ? 50 : 66;
        int pr = poll(pfds, (nfds_t)nfds, timeout_ms);
        if (pr < 0) {
            if (errno == EINTR) continue;
            break;
        }

        if (pfds[0].revents & POLLIN) {
            int nfd = accept(srv, NULL, NULL);
            if (nfd >= 0) {
                int rcvbuf = 4 * 1024 * 1024;
                setsockopt(nfd, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));
                int flags = fcntl(nfd, F_GETFL, 0);
                if (flags >= 0) {
                    fcntl(nfd, F_SETFL, flags | O_NONBLOCK);
                }
                int placed = 0;
                for (int i = 0; i < MAX_CLIENTS; i++) {
                    if (clients[i].fd < 0) {
                        clients[i].buf = malloc(FRAME_SIZE);
                        if (clients[i].buf) {
                            clients[i].fd = nfd;
                            clients[i].fill = 0;
                            placed = 1;
                        }
                        break;
                    }
                }
                if (!placed) {
                    close(nfd);
                }
            }
        }

        int wrote_frame = 0;
        for (int p = 1; p < nfds; p++) {
            if (!(pfds[p].revents & (POLLIN | POLLHUP | POLLERR))) continue;
            int ci = map_idx[p];
            while (clients[ci].fd >= 0) {
                ssize_t n = read(clients[ci].fd, clients[ci].buf + clients[ci].fill, FRAME_SIZE - clients[ci].fill);
                if (n < 0) {
                    if (errno == EINTR) continue;
                    if (errno == EAGAIN || errno == EWOULDBLOCK) break;
                    close(clients[ci].fd);
                    clients[ci].fd = -1;
                    free(clients[ci].buf);
                    clients[ci].buf = NULL;
                    clients[ci].fill = 0;
                    break;
                } else if (n == 0) {
                    close(clients[ci].fd);
                    clients[ci].fd = -1;
                    free(clients[ci].buf);
                    clients[ci].buf = NULL;
                    clients[ci].fill = 0;
                    break;
                } else {
                    clients[ci].fill += (size_t)n;
                    if (clients[ci].fill == FRAME_SIZE) {
                        memcpy(live_frame, clients[ci].buf, FRAME_SIZE);
                        clients[ci].fill = 0;
                        has_live_ever = 1;
                        last_live_ms = now_ms();
                        write_full(vfd, live_frame, FRAME_SIZE);
                        wrote_frame = 1;
                    }
                }
            }
        }

        if (!wrote_frame && pr == 0) {
            uint64_t age = now_ms() - last_live_ms;
            if (has_live_ever && age < 1500) {
                write_full(vfd, live_frame, FRAME_SIZE);
            } else {
                write_full(vfd, standby_frame, FRAME_SIZE);
            }
        }
    }

    for (int i = 0; i < MAX_CLIENTS; i++) {
        if (clients[i].fd >= 0) close(clients[i].fd);
        free(clients[i].buf);
    }
    close(srv);
    close(vfd);
    free(standby_frame);
    free(live_frame);
    return 0;
}
