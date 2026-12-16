# RADR SQWASH

Railway Assets and Drainage Research with SQWASH

[Weather](https://orgonag.github.io/railway-weather/) · [Drainage](https://orgonag.github.io/railway-weather/#drainage) · [SQWASH findings](https://orgonag.github.io/railway-weather/#sqwash)

An independent, noncommercial research dashboard for Saskatchewan and the adjoining railway corridor in Alberta. No railway or government agency endorses this project.

Choose a subdivision to see the forecast, official alerts and nearby gauges. Check the source time and any missing or stale readings before using a value. This dashboard cannot establish track condition or authorize movement. Use [official warnings](https://weather.gc.ca/) and follow the railway’s operating procedures.

SQWASH stands for Social Queue Washout Alert System for High Water. It opens on [Armley](https://orgonag.github.io/railway-weather/#sqwash-armley). Select [Mozart](https://orgonag.github.io/railway-weather/#sqwash-mozart) for the Wynyard subdivision case. In either tab, step through the alerts, notices and maps or open the short flowchart to see how local reports narrowed the search. These are historical findings. The site sends no alerts or inspection instructions.

## Updates

GitHub Actions schedules hourly checks. The three-hour forecast cycle runs separately from the observation times. Weekly checks refresh daily gauge and temperature archives. Jobs can start late or fail. Drainage can use completed batches while other locations wait for a retry. Check each reading’s time. Forecasts older than six hours are excluded from current ratings.

[Published feed status](https://orgonag.github.io/railway-weather/data/feed-status.json) gives the times and coverage for the deployed data. The files in this repository seed the first deployment. Scheduled runs restore verified data from the preceding deployment and publish a new site without creating hourly Git commits.

See [sources, attribution and limitations](public/docs/SOURCES.md). The [MIT licence](LICENSE) covers the application code. Data and [third-party software](public/third-party-licenses.txt) retain their own terms.
