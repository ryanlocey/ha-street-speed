# Street Speed

Measures the speed of cars crossing the Over-Garage camera's view and saves a picture of each one.

## Settings
- **username / password**: a Blue Iris login that can view the camera.
- **far_lane_ft / near_lane_ft**: distance between the two road cracks along where the tires run in each lane. Speeds in that lane scale with it.
- **alert_mph**: cars at or above this are counted as "over".
- **notify_over_percent**: how far over alert_mph a car must be before its `street_speed/car` message says `"notify": true` (default 10, so 35 mph becomes 38.5). Use it in an automation to send phone alerts only for clear speeders. 0 means every car over alert_mph.
- **speed_limit_mph**: drawn as a line on the speeds chart.
- **ai_url**: optional. Where CodeProject.AI runs, for the vehicle type (car, truck, bus, motorcycle, bicycle). Empty means port 32168 on the Blue Iris computer. `off` turns it off. Bicycles and people under 20 mph are left out of the counts.
- **watchers_topic**: optional. The MQTT topic Blue Iris posts show watchers to (default `show/watchers`). Each message while the show is on adds one to "Show watchers tonight" or "People watching the show tonight". A night runs noon to noon.
- **slow_topic**: optional. A second Blue Iris topic (default `show/slow`) for vehicles that slowed down for the show; counted in "Cars that slowed for the show tonight".
- **keep_pictures_days**: older pictures are deleted. 0 turns pictures off. The list of speeds is always kept.
- **min_sun_elevation**: pauses when the sun is lower than this, in degrees. Low sun, headlights and shadows cause false readings.
- **pause_while_on**: an entity that pauses measuring while it is on, such as the light show switch. Leave empty to never pause.
- **stream_url**: optional. A full video address to use instead of Blue Iris, such as the camera's own low-resolution stream.

## Where things are
- The "Street Speed" device in Home Assistant (under MQTT)
- Files: the `share` folder, then `street_speed`: `speeds.csv` and `pictures`
- MQTT topic `street_speed/car` gets one message per car, for automations: speed, direction, lane, `type`, `color`, `vehicle` (color and type together), `notify`
- `image.street_speed_chart`: each car's speed by time of day and cars an hour over the last 7 days, redrawn at most every 10 minutes
- Color comes from the picture. Very dark paint (dark green, navy in shade) often reads as black.

## Running on another computer
The same code runs on its own, for example on the Blue Iris PC, which takes the work off the Home Assistant computer. See `windows/README.md`. Stop this app in Home Assistant first: both cannot run at once. Running on its own, it restarts by itself within a minute when its files or options.json change.

## Limits
- Speeds are estimates for your own interest, not for enforcement.
- If the camera moves or its view changes, it must be recalibrated.
- Two cars crossing together are skipped, not guessed.
