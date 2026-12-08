import yaml

text = "a: 1"
data = yaml.safe_load(text)
other = yaml.load(text, Loader=yaml.SafeLoader)
