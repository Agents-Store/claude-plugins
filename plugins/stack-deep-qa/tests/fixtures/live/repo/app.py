import subprocess

import yaml


def run(command, text):
    subprocess.run(command, shell=True)
    return yaml.load(text)
