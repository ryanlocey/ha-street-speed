# Street Speed

Measures the speed of cars crossing the Over-Garage camera's view and saves a picture of each one.

## Settings
- **username / password**: a Blue Iris login that can view the camera.
- **far_lane_ft / near_lane_ft**: distance between the two road cracks along where the tires run in each lane. Speeds in that lane scale with it.
- **alert_mph**: cars at or above this are counted as "over".
- **notify_over_percent**: how far over alert_mph a car must be before its `street_speed/car` message says `"notify": true` (default 10, so 35 mph becomes 38.5). Use it in an automation to send phone alerts only for clear speeders. 0 means every car over alert_mph.
- **keep_pictures_days**: older pictures are deleted. 0 turns pictures off. The list of speeds is always kept.
- **min_sun_elevation**: pauses when the sun is lower than this, in degrees. Low sun, headlights and shadows cause false readings.
- **pause_while_on**: an entity that pauses measuring while it is on, such as the light show switch. Leave empty to never pause.
- **stream_url**: optional. A full video address to use instead of Blue Iris, such as the camera's own low-resolution stream.

## Where things are
- The "Street Speed" device in Home Assistant (under MQTT)
- Files: the `share` folder, then `street_speed`: `speeds.csv` and `pictures`
- MQTT topic `street_speed/car` gets one message per car, for automations

## Limits
- Speeds are estimates for your own interest, not for enforcement.
- If the camera moves or its view changes, it must be recalibrated.
- Two cars crossing together are skipped, not guessed.
