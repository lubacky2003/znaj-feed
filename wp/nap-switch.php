<?php
/**
 * Перехід сайту на один спільний фід GitHub у News Auto Parser.
 *
 *   wp eval-file nap-switch.php check  <feed_url>
 *   wp eval-file nap-switch.php export <file.json>                       - шаблон кампанії (для сайту без кампаній)
 *   wp eval-file nap-switch.php switch <feed_url> <default_cat_id> <style> [template.json]
 *   wp eval-file nap-switch.php rollback                                  - повернути старі кампанії як були
 *
 * style: news | fashion
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}
$mode = $args[0] ?? 'check';
$NEW  = 'Фід GitHub - усі джерела';

function ns_campaigns() {
	return get_posts( array( 'post_type' => 'nap_campaign', 'post_status' => 'any', 'numberposts' => -1, 'orderby' => 'ID', 'order' => 'DESC' ) );
}

function ns_feed_count( $url ) {
	$r = wp_remote_get( $url . '?t=' . time(), array( 'timeout' => 30 ) );
	if ( is_wp_error( $r ) ) {
		return 'ПОМИЛКА: ' . $r->get_error_message();
	}
	$code = wp_remote_retrieve_response_code( $r );
	$n    = substr_count( wp_remote_retrieve_body( $r ), '<item>' );
	return "HTTP $code, новин у фіді: $n";
}

function ns_prompts( $style, $site ) {
	$tone = 'fashion' === $style
		? 'Пиши легко і живо, як модний онлайн-журнал, але без вигадок.'
		: 'Пиши стримано, як новинне агентство.';
	$title = '[gpt]Визнач мову заголовка нижче. Якщо він не українською - точно переклади його українською. Якщо українською - перефразуй іншими словами, зберігши зміст. '
		. 'До 90 символів, без двокрапки, без лапок на початку й у кінці, замість довгого тире став дефіс "-", не згадуй назви ЗМІ та сайтів. Виведи лише заголовок.' . "\n"
		. 'Заголовок: [original_title][/gpt]';
	$content = '[gpt]Ти редактор сайту ' . $site . '. ' . $tone . ' Визнач мову тексту нижче.' . "\n"
		. 'Якщо текст НЕ українською - зроби точний переклад українською абзац за абзацом: не переписуй, не скорочуй і нічого не додавай, збережи структуру, цифри, імена, назви брендів і цитати; наявні підзаголовки оформи як <h2>/<h3>.' . "\n"
		. 'Якщо текст українською - перепиши його своїми словами, зберігши всі факти, цифри, імена й цитати: вступ 2-3 речення, далі розділи з підзаголовками <h2> і за потреби <h3>, у кожному розділі щонайменше 2 речення.' . "\n"
		. 'В обох випадках: прибери назви ЗМІ та сайтів-джерел, заклики підписатися, рекламу і ставки; не додавай висновків, порад і оцінок, яких немає в оригіналі; замість довгого тире став дефіс "-"; не вказуй точних адрес влучань (вулиць, будинків, станцій метро). '
		. 'Збережи теги <img> на їхніх місцях. Виведи лише HTML статті без <h1> і без пояснень.' . "\n\n"
		. 'Текст:' . "\n" . '[matched_content][/gpt]';
	return array( $title, $content );
}

if ( 'check' === $mode ) {
	echo 'NAP: ' . ( defined( 'NAP_VERSION' ) ? NAP_VERSION : ( post_type_exists( 'nap_campaign' ) ? 'активний' : 'НЕ АКТИВНИЙ' ) ) . "\n";
	$s = get_option( 'nap_settings' );
	echo 'OpenAI ключ: ' . ( ! empty( $s['openai_key'] ) ? 'є' : 'НЕМАЄ' ) . "\n";
	if ( ! empty( $args[1] ) ) {
		echo 'Фід: ' . ns_feed_count( $args[1] ) . "\n";
	}
	echo 'mu-plugin рубрик: ' . ( function_exists( 'sfc_map' ) ? 'є' : 'немає' ) . "\n";
	foreach ( ns_campaigns() as $p ) {
		echo "  #{$p->ID} [{$p->post_status}] {$p->post_title}\n";
	}
	return;
}

if ( 'export' === $mode ) {
	$c = ns_campaigns();
	$c = array_values( array_filter( $c, function ( $p ) {
		return is_array( get_post_meta( $p->ID, '_nap', true ) );
	} ) );
	if ( ! $c ) {
		echo "Немає кампаній для шаблону\n";
		return;
	}
	file_put_contents( $args[1], wp_json_encode( array(
		'meta'     => get_post_meta( $c[0]->ID, '_nap', true ),
		'settings' => get_option( 'nap_settings' ),
	) ) );
	echo "Шаблон з #{$c[0]->ID} записано в {$args[1]}\n";
	return;
}

if ( 'rollback' === $mode ) {
	foreach ( ns_campaigns() as $p ) {
		$was = get_post_meta( $p->ID, '_ns_was_status', true );
		if ( $p->post_title === $NEW ) {
			wp_update_post( array( 'ID' => $p->ID, 'post_status' => 'draft' ) );
			echo "#{$p->ID} нова кампанія -> draft\n";
		} elseif ( $was ) {
			wp_update_post( array( 'ID' => $p->ID, 'post_status' => $was ) );
			delete_post_meta( $p->ID, '_ns_was_status' );
			echo "#{$p->ID} -> $was\n";
		}
	}
	return;
}

if ( 'switch' !== $mode ) {
	echo "Невідомий режим\n";
	return;
}

$feed  = $args[1] ?? '';
$cat   = (int) ( $args[2] ?? 0 );
$style = $args[3] ?? 'news';
if ( ! $feed || ! $cat ) {
	echo "Потрібно: switch <feed_url> <default_cat_id> <style>\n";
	return;
}
$fc = ns_feed_count( $feed );
echo "Фід: $fc\n";
if ( ! preg_match( '/новин у фіді: ([1-9]\d*)/u', $fc ) ) {
	echo "Фід порожній або недоступний - нічого не змінюю.\n";
	return;
}

// шаблон налаштувань: остання кампанія сайту або файл з іншого сайту
$base = null;
foreach ( ns_campaigns() as $p ) {
	$m = get_post_meta( $p->ID, '_nap', true );
	if ( is_array( $m ) && $p->post_title !== $NEW ) {
		$base = $m;
		echo "Шаблон: #{$p->ID} {$p->post_title}\n";
		break;
	}
}
if ( ! $base && ! empty( $args[4] ) && is_readable( $args[4] ) ) {
	$t    = json_decode( file_get_contents( $args[4] ), true );
	$base = $t['meta'] ?? null;
	$s    = get_option( 'nap_settings' );
	if ( empty( $s['openai_key'] ) && ! empty( $t['settings'] ) ) {
		update_option( 'nap_settings', $t['settings'] );
		echo "Налаштування NAP (OpenAI ключ, модель) скопійовано з шаблону\n";
	}
	echo "Шаблон: файл {$args[4]}\n";
}
if ( ! $base ) {
	echo "Немає шаблону кампанії\n";
	return;
}

list( $pt, $pc ) = ns_prompts( $style, wp_parse_url( home_url(), PHP_URL_HOST ) );
$m = $base;
foreach ( array( 'cg_site_urls', 'cg_site_link_re', 'cg_site_list', 'cg_site_content', 'cg_site_remove', 'cg_site_drop',
	'cg_post_strip_by_words', 'camp_post_execlude', 'camp_post_exact' ) as $k ) {
	$m[ $k ] = '';
}
$m = array_merge( $m, array(
	'camp_type'          => 'feeds',
	'feeds'              => $feed,
	'camp_post_category' => (string) $cat,
	'camp_post_status'   => 'publish',
	'camp_post_title'    => $pt,
	'camp_post_content'  => $pc,
	'cg_posts_per_run'   => 2,
	'OPT_TRANSLATE'      => 0,
	'OPT_CACHE'          => 1,
	'OPT_CUSTOM_SLUG'    => 0,
	'cg_min_length'      => 500,
	'OPT_MIN_LENGTH'     => 500,
	'cg_len_factor'      => 1.1,
	'cg_len_min'         => 400,
) );
if ( array_key_exists( 'OPT_SIMILAR_SKIP', $base ) ) {
	$m['OPT_SIMILAR_SKIP'] = 1;
}

$id = 0;
foreach ( ns_campaigns() as $p ) {
	if ( $p->post_title === $NEW ) {
		$id = $p->ID;
	}
}
if ( ! $id ) {
	$id = wp_insert_post( array( 'post_type' => 'nap_campaign', 'post_title' => $NEW, 'post_status' => 'publish' ) );
}
wp_update_post( array( 'ID' => $id, 'post_status' => 'publish' ) );
update_post_meta( $id, '_nap', $m );
echo "Нова кампанія #$id «$NEW» - publish, рубрика за замовчуванням $cat\n";

foreach ( ns_campaigns() as $p ) {
	if ( $p->ID === $id || 'draft' === $p->post_status ) {
		continue;
	}
	update_post_meta( $p->ID, '_ns_was_status', $p->post_status );
	wp_update_post( array( 'ID' => $p->ID, 'post_status' => 'draft' ) );
	echo "  #{$p->ID} {$p->post_title} -> draft\n";
}
echo "Готово. Відкат: wp eval-file nap-switch.php rollback\n";
