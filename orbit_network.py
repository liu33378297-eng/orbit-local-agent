"""A single, human-approved HTTPS GET. The AppContainer never receives a network capability."""
import http.client
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit

def validate(url,domains):
    if not url.isascii() or any(ord(c)<=32 or ord(c)==127 or c=='\\' for c in url) or len(url)>2048:
        raise ValueError('仅接受不含空白的 ASCII HTTPS 地址')
    p=urlsplit(url)
    if p.scheme!='https' or p.netloc.lower()!=p.hostname or p.fragment or not p.hostname:
        raise ValueError('仅允许标准 HTTPS 域名，不带端口、用户信息或片段')
    if p.hostname not in domains or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}',p.hostname):
        raise PermissionError('请先在项目权限中明确允许该域名')
    return p

def fetch(p):
    addr=socket.getaddrinfo(p.hostname,443,type=socket.SOCK_STREAM)[0][4][0]
    ip=ipaddress.ip_address(addr)
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise PermissionError('禁止非公网地址')
    c=http.client.HTTPSConnection(p.hostname,timeout=10)
    try:
        with socket.create_connection((addr,443),timeout=10) as sock:
            c.sock=ssl.create_default_context().wrap_socket(sock,server_hostname=p.hostname)
            c.request('GET',(p.path or '/')+('?'+p.query if p.query else ''))
            res=c.getresponse()
            if res.status!=200:
                raise ValueError(f'HTTP {res.status}，禁止重定向')
            return res.read(32768).decode('utf8','replace')
    finally:
        c.close()

