"""A proactive projection has no request Source and passes missing temperature."""
import json
import sys


def project(value):
    source = value['sources']['temperature']
    return {'temperature': source['value']['payload']['data']['value'] if source['available'] else None}


if __name__ == '__main__':
    json.dump(project(json.load(sys.stdin)), sys.stdout, allow_nan=False)
    sys.stdout.write('\n')
