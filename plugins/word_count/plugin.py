import json
import sys


def main():
    payload = json.load(sys.stdin)
    text = payload['arguments']['text']
    result = {
        'chars': len(text),
        'lines': len(text.splitlines()) if text else 0,
        'words': len(text.split()),
    }
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
