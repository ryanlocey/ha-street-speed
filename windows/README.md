# Street Speed on the Blue Iris PC

Runs the same code as the Home Assistant app, on the Blue Iris computer. Home Assistant still gets every
sensor, picture and chart over MQTT; only the video work moves.

1. Install Python 3.13 from python.org (tick **Add python.exe to PATH**).
2. Download this repository (Code > Download ZIP) and unzip it to `C:\StreetSpeed`.
3. Copy `windows\options.example.json` to `street_speed\options.json` and fill in:
   - the Blue Iris username and password (the same ones the app uses now),
   - `mqtt_host` and `ha_url`: the Home Assistant computer's address,
   - an MQTT login (the one Blue Iris uses works),
   - `ha_token`: in Home Assistant, your profile > Security > Long-lived access tokens > Create token.
   It is read for the sun position and the light show switch.
4. In Home Assistant, stop the Street Speed app and turn off **Start on boot**.
5. Double-click `windows\start.bat` and check `street_speed.log` says "Connected to MQTT" and then "Watching".
6. To start it with Windows: open Command Prompt as administrator and run
   `schtasks /Create /TN "Street Speed" /TR "C:\StreetSpeed\windows\start.bat" /SC ONSTART /RU SYSTEM /DELAY 0001:00`

Pictures and `speeds.csv` are kept in `C:\StreetSpeed\street_speed\street_speed` instead of the Home Assistant share.
To update, download the ZIP again and copy it over the folder, keeping `street_speed\options.json`.
To go back, stop the task, then start the app in Home Assistant again.
