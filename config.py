import socket

# https://stackoverflow.com/a/28950776
def get_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0)
    try:
        s.connect(("10.254.254.254", 1))
        IP = s.getsockname()[0]
    except Exception:
        IP = "127.0.0.1"
    finally:
        s.close()
    return IP


ip = get_ip()
port = 8000
response_compression = True  # True answers lz77 requests with lz77; only worth it over a slow link
verbose_log = True
reload = True  # set False on a production server; restarts on code change drop game connections
keep_alive = 300  # seconds an idle game connection stays open (games reuse HTTP/1.1 connections)

# Who may use the web interface (/webui) and the web api of the games (/iidx, /ddr, /gfdm) besides this computer
# itself: they show and change every player's card number and PIN. Addresses ("192.168.0.10") or whole networks
# ("192.168.0.0/24") of the computers the server is looked after from. Cabinets do not need to be listed.
web_allowed = []

arcade = "Manhwa"
paseli = 10000
maintenance_mode = False
