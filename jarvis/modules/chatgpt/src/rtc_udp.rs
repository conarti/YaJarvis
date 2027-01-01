//! Poll-based WebRTC datagrams over an authenticated, loopback-only SOCKS UDP association.
//! The socket supplied by ICE is retained for its candidate address but never sends media.
use super::rtc_runtime::Route;
use std::{
    io::{self, IoSliceMut},
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, UdpSocket},
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context, Poll, Waker},
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt, ReadBuf},
    net::{TcpStream, UdpSocket as AsyncSocket},
};
use webrtc::runtime::{AsyncUdpSocket, RecvMeta, Transmit};

struct Association {
    control: TcpStream,
    relay: AsyncSocket,
}

#[derive(Default)]
struct Inner {
    ready: OnceLock<Result<AsyncSocket, io::ErrorKind>>,
    closed: AtomicBool,
    wakers: Mutex<Vec<Waker>>,
}

impl Inner {
    fn register_waker(&self, waker: &Waker) {
        if waker.will_wake(Waker::noop()) {
            return;
        }
        let mut wakers = self.wakers.lock().unwrap();
        if wakers.len() >= 8 {
            wakers.clear();
        }
        if !wakers.iter().any(|w| w.will_wake(waker)) {
            wakers.push(waker.clone());
        }
    }

    fn wake_all(&self) {
        let wakers: Vec<Waker> = self.wakers.lock().unwrap().drain(..).collect();
        for waker in wakers {
            waker.wake();
        }
    }
}

pub(super) struct Socket {
    candidate: UdpSocket,
    route: Route,
    armed: Arc<AtomicBool>,
    started: AtomicBool,
    inner: Arc<Inner>,
    task: Mutex<Option<tokio::task::JoinHandle<()>>>,
}

impl std::fmt::Debug for Socket {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("SocksUdpSocket")
    }
}

impl Drop for Socket {
    fn drop(&mut self) {
        if let Some(task) = self.task.get_mut().unwrap().take() {
            task.abort();
        }
    }
}

impl Socket {
    pub fn new(candidate: UdpSocket, route: Route, armed: Arc<AtomicBool>) -> io::Result<Self> {
        candidate.local_addr()?;
        let socket = Self {
            candidate,
            route,
            armed,
            started: AtomicBool::new(false),
            inner: Arc::default(),
            task: Mutex::new(None),
        };
        if socket.armed.load(Ordering::Acquire) {
            socket.ensure_started();
        }
        Ok(socket)
    }

    pub fn arm(&self) {
        self.armed.store(true, Ordering::Release);
        self.ensure_started();
    }

    fn ensure_started(&self) {
        if self.started.swap(true, Ordering::AcqRel) {
            return;
        }
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            self.started.store(false, Ordering::Release);
            return;
        };
        let route = self.route.clone();
        let inner = self.inner.clone();
        let join = handle.spawn(async move {
            let opened = tokio::time::timeout(Duration::from_secs(10), open(route))
                .await
                .map_err(|_| {
                    io::Error::new(io::ErrorKind::TimedOut, "SOCKS UDP association timeout")
                })
                .and_then(|res| res);
            match opened {
                Ok(Association { mut control, relay }) => {
                    let _ = inner.ready.set(Ok(relay));
                    inner.wake_all();
                    let mut byte = [0u8; 1];
                    let _ = control.read(&mut byte).await;
                    inner.closed.store(true, Ordering::Release);
                    inner.wake_all();
                }
                Err(err) => {
                    let _ = inner.ready.set(Err(err.kind()));
                    inner.closed.store(true, Ordering::Release);
                    inner.wake_all();
                }
            }
        });
        *self.task.lock().unwrap() = Some(join);
        self.inner.wake_all();
    }

    fn poll_ready(&self, cx: &mut Context<'_>, force_arm: bool) -> Poll<io::Result<&AsyncSocket>> {
        if force_arm {
            self.arm();
        } else if !self.armed.load(Ordering::Acquire) {
            self.inner.register_waker(cx.waker());
            if !self.armed.load(Ordering::Acquire) {
                return Poll::Pending;
            }
        }
        self.ensure_started();
        loop {
            if let Some(result) = self.inner.ready.get() {
                return match result {
                    Ok(_) if self.inner.closed.load(Ordering::Acquire) => Poll::Ready(Err(
                        io::Error::new(
                            io::ErrorKind::ConnectionAborted,
                            "SOCKS UDP association closed",
                        ),
                    )),
                    Ok(relay) => Poll::Ready(Ok(relay)),
                    Err(kind) => Poll::Ready(Err(io::Error::new(
                        *kind,
                        "SOCKS UDP association closed",
                    ))),
                };
            }
            self.inner.register_waker(cx.waker());
            if self.inner.ready.get().is_none() {
                return Poll::Pending;
            }
        }
    }
}

pub(super) async fn warm(route: Route) {
    let Ok(Ok(Association { control: _control, relay })) =
        tokio::time::timeout(Duration::from_secs(2), open(route)).await
    else {
        return;
    };
    let port = relay.local_addr().map(|a| a.port()).unwrap_or(0).to_be_bytes();
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
        .to_le_bytes();
    let mut stun = [0u8; 20];
    stun[..8].copy_from_slice(&[0x00, 0x01, 0x00, 0x00, 0x21, 0x12, 0xa4, 0x42]);
    stun[8..10].copy_from_slice(&port);
    stun[10..20].copy_from_slice(&nanos[..10]);
    let target = SocketAddr::new(IpAddr::V4(Ipv4Addr::new(162, 159, 207, 0)), 3478);
    if let Ok(packet) = encode(target, &stun)
        && relay.send(&packet).await.is_ok()
    {
        let mut buf = [0u8; 256];
        let _ = tokio::time::timeout(Duration::from_millis(800), relay.recv(&mut buf)).await;
    }
}

async fn open(route: Route) -> io::Result<Association> {
    let local: SocketAddr = if route.address.is_ipv4() {
        (Ipv4Addr::LOCALHOST, 0).into()
    } else {
        (Ipv6Addr::LOCALHOST, 0).into()
    };
    let relay = AsyncSocket::bind(local).await?;
    let mut control = TcpStream::connect(route.address).await?;
    control.set_nodelay(true)?;
    control.write_all(&[5, 1, 2]).await?;
    let mut reply = [0; 2];
    control.read_exact(&mut reply).await?;
    if reply != [5, 2] {
        return Err(io::Error::other("SOCKS authentication required"));
    }
    let mut auth = vec![1, route.user.len() as u8];
    auth.extend(route.user);
    auth.push(route.pass.len() as u8);
    auth.extend(route.pass);
    control.write_all(&auth).await?;
    control.read_exact(&mut reply).await?;
    if reply != [1, 0] {
        return Err(io::Error::other("SOCKS authentication rejected"));
    }
    let mut request = encode(relay.local_addr()?, &[])?;
    request[..3].copy_from_slice(&[5, 3, 0]);
    control.write_all(&request).await?;
    let mut header = [0; 4];
    control.read_exact(&mut header).await?;
    if header[..3] != [5, 0, 0] {
        return Err(io::Error::other("VPN rejected UDP association"));
    }
    let address: IpAddr = match header[3] {
        1 => {
            let mut ip = [0; 4];
            control.read_exact(&mut ip).await?;
            Ipv4Addr::from(ip).into()
        }
        4 => {
            let mut ip = [0; 16];
            control.read_exact(&mut ip).await?;
            Ipv6Addr::from(ip).into()
        }
        _ => return Err(io::Error::other("VPN UDP relay must have a loopback IP")),
    };
    let port = control.read_u16().await?;
    let address = if address.is_unspecified() {
        route.address.ip()
    } else {
        address
    };
    if !address.is_loopback() || port == 0 {
        return Err(io::Error::other("VPN UDP relay must be local"));
    }
    relay.connect((address, port)).await?;
    Ok(Association { control, relay })
}

fn encode(target: SocketAddr, payload: &[u8]) -> io::Result<Vec<u8>> {
    if payload.len() > 8_190 || target.port() == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "ICE UDP packet too large or invalid destination",
        ));
    }
    let mut bytes = vec![0, 0, 0];
    match target.ip() {
        IpAddr::V4(ip) => {
            bytes.push(1);
            bytes.extend(ip.octets());
        }
        IpAddr::V6(ip) => {
            bytes.push(4);
            bytes.extend(ip.octets());
        }
    }
    bytes.extend(target.port().to_be_bytes());
    bytes.extend(payload);
    Ok(bytes)
}

fn decode(bytes: &[u8]) -> Option<(SocketAddr, &[u8])> {
    if bytes.get(..3)? != [0, 0, 0] {
        return None;
    }
    let (ip, end): (IpAddr, usize) = match *bytes.get(3)? {
        1 => (
            Ipv4Addr::from(<[u8; 4]>::try_from(bytes.get(4..8)?).ok()?).into(),
            8,
        ),
        4 => (
            Ipv6Addr::from(<[u8; 16]>::try_from(bytes.get(4..20)?).ok()?).into(),
            20,
        ),
        _ => return None,
    };
    let port = u16::from_be_bytes(bytes.get(end..end + 2)?.try_into().ok()?);
    if port == 0 {
        return None;
    }
    Some((SocketAddr::new(ip, port), bytes.get(end + 2..)?))
}

impl AsyncUdpSocket for Socket {
    fn local_addr(&self) -> io::Result<SocketAddr> {
        self.candidate.local_addr()
    }

    fn poll_send(&self, cx: &mut Context<'_>, transmit: &Transmit<'_>) -> Poll<io::Result<usize>> {
        let packet = encode(transmit.destination, transmit.contents)?;
        let relay = std::task::ready!(self.poll_ready(cx, true))?;
        std::task::ready!(relay.poll_send(cx, &packet))?;
        Poll::Ready(Ok(transmit.contents.len()))
    }

    fn poll_recv(
        &self,
        cx: &mut Context<'_>,
        bufs: &mut [IoSliceMut<'_>],
        meta: &mut [RecvMeta],
    ) -> Poll<io::Result<usize>> {
        if bufs.is_empty() || meta.is_empty() {
            return Poll::Ready(Ok(0));
        }
        let relay = std::task::ready!(self.poll_ready(cx, false))?;
        let mut packet = [0; 65_535];
        // Limit malformed relay packets per poll, so a noisy relay cannot starve the reactor.
        for _ in 0..8 {
            let mut buffer = ReadBuf::new(&mut packet);
            match relay.poll_recv(cx, &mut buffer) {
                Poll::Pending => {
                    self.inner.register_waker(cx.waker());
                    if self.inner.closed.load(Ordering::Acquire) {
                        return Poll::Ready(Err(io::Error::new(
                            io::ErrorKind::ConnectionAborted,
                            "SOCKS UDP association closed",
                        )));
                    }
                    return Poll::Pending;
                }
                Poll::Ready(Err(err)) => return Poll::Ready(Err(err)),
                Poll::Ready(Ok(())) => {}
            }
            let Some((addr, payload)) = decode(buffer.filled()) else {
                continue;
            };
            if payload.len() > bufs[0].len() {
                continue;
            } // never pass a truncated RTP/DTLS packet
            bufs[0][..payload.len()].copy_from_slice(payload);
            meta[0] = RecvMeta::default();
            meta[0].addr = addr;
            meta[0].len = payload.len();
            meta[0].stride = payload.len().max(1);
            return Poll::Ready(Ok(1));
        }
        cx.waker().wake_by_ref();
        Poll::Pending
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn udp_associate_accepts_unspecified_bind_addr_and_rejects_external() {
        for (bind_ip, ok) in [([0, 0, 0, 0], true), ([192, 0, 2, 1], false)] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let udp_relay = AsyncSocket::bind("127.0.0.1:0").await.unwrap();
            let relay_port = udp_relay.local_addr().unwrap().port();
            let route = Route {
                address: listener.local_addr().unwrap(),
                user: b"u".to_vec(),
                pass: b"p".to_vec(),
                udp: true,
            };
            let server = tokio::spawn(async move {
                let (mut s, _) = listener.accept().await.unwrap();
                let mut g = [0; 3];
                s.read_exact(&mut g).await.unwrap();
                s.write_all(&[5, 2]).await.unwrap();
                let mut a = [0; 5];
                s.read_exact(&mut a).await.unwrap();
                s.write_all(&[1, 0]).await.unwrap();
                let mut req = [0; 10];
                s.read_exact(&mut req).await.unwrap();
                assert_eq!(&req[..3], &[5, 3, 0]);
                let mut resp = vec![5, 0, 0, 1];
                resp.extend(bind_ip);
                resp.extend(relay_port.to_be_bytes());
                s.write_all(&resp).await.unwrap();
                if ok {
                    let mut pkt = [0; 64];
                    let (n, from) = udp_relay.recv_from(&mut pkt).await.unwrap();
                    let (dst, data) = decode(&pkt[..n]).unwrap();
                    assert_eq!(data, b"ping");
                    let reply = encode(dst, b"pong").unwrap();
                    udp_relay.send_to(&reply, from).await.unwrap();
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            });
            let res = open(route).await;
            assert_eq!(res.is_ok(), ok);
            if let Ok(assoc) = res {
                let target: SocketAddr = "198.51.100.7:3478".parse().unwrap();
                assoc.relay.send(&encode(target, b"ping").unwrap()).await.unwrap();
                let mut buf = [0; 64];
                let n = assoc.relay.recv(&mut buf).await.unwrap();
                assert_eq!(decode(&buf[..n]).unwrap().1, b"pong");
            }
            server.await.unwrap();
        }
    }
}
