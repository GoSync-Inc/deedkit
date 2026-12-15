"""Run under launchd on the USB host. Bind to loopback or its private tailnet address."""

import argparse
import ipaddress
import sys

import uvicorn

from .app import create_app


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (['share-image'], ['gallery-image']):
        from . import bb_images
        parser = argparse.ArgumentParser(description='Read one PNG/JPEG from stdin in the bound BB thread.')
        parser.add_argument('--config', required=True)
        if argv[0] == 'share-image':
            parser.description = (
                'Prepare one PNG/JPEG from stdin in the bound BB thread. '
                'Choose a fresh UUID before sharing and pass it with --request-id. '
                'Return the image ID in your reply. It proves local availability only. Delivery is unconfirmed.'
            )
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument('--request-id', metavar='UUID', help='Keep this UUID to recover lost output')
            mode.add_argument('--read-receipt', metavar='UUID',
                              help='After interruption, look up the same UUID without stdin. '
                                   'If missing, report the result as unknown. Do not publish again.')
        args = parser.parse_args(argv[1:])
        if argv[0] == 'share-image' and args.read_receipt is not None:
            print(bb_images.share_receipt(args.config, args.read_receipt))
            return
        raw = sys.stdin.buffer.read(bb_images.MAX_BYTES + 1)
        if argv[0] == 'share-image':
            print(bb_images.publish(args.config, raw, request_id=args.request_id))
        else:
            import json
            print(json.dumps(bb_images.gallery(args.config, raw)))
        return
    if argv[:1] == ['secret']:
        # App secrets for ${secret:NAME}: `deedkit-android secret set|list|delete` (ANYM-969).
        from .secrets import main as secrets_main
        raise SystemExit(secrets_main(argv[1:]))
    if argv[:1] == ['phone-mcp']:
        # The local agent's stdio tool server, started by the engine from the run's config (ANYM-971).
        from .phone_mcp import main as phone_main
        raise SystemExit(phone_main(argv[1:]))
    if argv[:1] == ['engine']:
        # `deedkit-android engine probe claude|codex --config FILE`: the build and enable probe (ANYM-971).
        from .engine_probe import engine_main
        raise SystemExit(engine_main(argv[1:]))
    parser = argparse.ArgumentParser(epilog='App secrets: deedkit-android secret set|list|delete --config FILE.')
    parser.add_argument("--config", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=13246)
    args = parser.parse_args(argv)
    address = ipaddress.ip_address(args.host)
    if not (address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")):
        parser.error("bind to loopback or a Tailscale IPv4 address")
    from . import app as service
    service.AGENT_URL = f'http://{args.host}:{args.port}'  # Runs of the local agent call back on this address.
    # Leave headroom beyond the gateway's five-second idle pool expiry and
    # tailnet transit, so it retires a connection before this server closes it.
    uvicorn.run(create_app(args.config), host=args.host, port=args.port, access_log=False,
                timeout_keep_alive=30)


if __name__ == "__main__":
    main()
