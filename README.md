# znaj-feed

Зведена стрічка новин для сайту: https://lubacky2003.github.io/znaj-feed/news_feed.xml

- `sources.yaml` - джерела і рубрики (після зміни - commit, фід перезбереться)
- `feedgen/build.py` - генератор (той самий, що в bolel-ik-feed)
- `wp/site-feed-cats.php` - mu-plugin: рубрики сайту за тегами <category> + захист від дублів
- `wp/nap-switch.php` - перехід News Auto Parser на цей фід (стара кампанії -> чернетки)
- Стан останнього запуску: https://lubacky2003.github.io/znaj-feed/state/last_run.json
