# PFS National Payment Amount File automation


```
python main.py list                  # show every file currently on CMS.gov
python main.py sync PFREV26A         # download+parse+store ONE file
python main.py check                 # look for anything not processed yet, process it
python main.py schedule              # run `check` every N days, forever
python main.py report                # print what's in the database
```


## Setup

```
pip install -r requirements.txt
cp .env.example .env   # fill in SMTP creds if you want email alerts
python main.py list
python main.py sync PFREV26A
```
