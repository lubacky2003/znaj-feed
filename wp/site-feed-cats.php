<?php
/**
 * Plugin Name: Site Feed Categories (znaj.org)
 * Description: Рубрики для статей News Auto Parser з фіду lubacky2003.github.io/znaj-feed (за тегами <category> кожної новини) + захист від дублів зі старими кампаніями.
 * Author: Oleksii Lybatskyi
 * Version: 1.1.0
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

const SFC_ITEMS_URL = 'https://lubacky2003.github.io/znaj-feed/state/items.json';

/** Рубрика фіду => term_id на znaj.org. */
function sfc_map() {
	return array(
		'Регіони'            => 17,
		'Київ'               => 18,
		'Дніпро'             => 19,
		'Одеса'              => 36,
		'Львів'              => 30,
		'Харків'             => 31,
		'Черкаси'            => 34,
		'Чернігів'           => 33,
		'Кропивницький'      => 32,
		'Чернівці'           => 35,
		'Івано-Франківськ'   => 37,
		'Біла Церква'        => 38,
		'Вишневе'            => 66,
		'Світові новини'     => 46,
		'Війна'              => 26,
		'Політика'           => 1055,
		'Фінанси'            => 42,
		'Суспільство'        => 27,
		'Життя'              => 28,
		'Здоров\'я'          => 29,
		'Освіта'             => 45,
		'Туризм'             => 40,
		'IT-новини'          => 16,
		'Спорт'              => 14,
		'Футбол'             => 15,
		'Теніс'              => 44,
		'Формула-1'          => 25,
		'Цікаве'             => 67,
		'Новини моди'        => 41,
	);
}

function sfc_term_id( $v ) {
	if ( is_int( $v ) ) {
		return $v;
	}
	list( $slug, $name, $parent ) = $v;
	$t = get_term_by( 'slug', $slug, 'category' );
	if ( $t ) {
		return (int) $t->term_id;
	}
	$r = wp_insert_term( $name, 'category', array( 'slug' => $slug, 'parent' => $parent ) );
	return is_wp_error( $r ) ? 0 : (int) $r['term_id'];
}

/** link => [категорії], кеш 4 хв. */
function sfc_items( $force = false ) {
	$m = $force ? false : get_transient( 'sfc_items' );
	if ( is_array( $m ) ) {
		return $m;
	}
	$r = wp_remote_get( SFC_ITEMS_URL . '?t=' . time(), array( 'timeout' => 20 ) );
	if ( is_wp_error( $r ) || 200 !== wp_remote_retrieve_response_code( $r ) ) {
		return array();
	}
	$m = array();
	foreach ( (array) json_decode( wp_remote_retrieve_body( $r ), true ) as $it ) {
		if ( ! empty( $it['link'] ) ) {
			$m[ sfc_norm( $it['link'] ) ] = (array) ( $it['categories'] ?? array() );
		}
	}
	set_transient( 'sfc_items', $m, 4 * MINUTE_IN_SECONDS );
	return $m;
}

function sfc_norm( $u ) {
	$u = preg_replace( '#([?&])utm_[^=&]+=[^&]*#', '$1', trim( (string) $u ) );
	return rtrim( preg_replace( '#^https?://(www\.)?#i', '', $u ), '/?&' );
}

/** Шукаємо в мета-полях запису посилання на новину з фіду. */
function sfc_find_cats( $post_id ) {
	$meta = get_post_meta( $post_id );
	// тільки статті News Auto Parser (мають мета-поля з префіксом _nap / nap_)
	if ( ! preg_grep( '/^_?nap/i', array_keys( $meta ) ) ) {
		return null;
	}
	$urls = array();
	foreach ( $meta as $k => $vals ) {
		foreach ( (array) $vals as $v ) {
			if ( is_string( $v ) && preg_match( '#^https?://#i', $v ) && strlen( $v ) < 1000 ) {
				$urls[] = $v;
			}
		}
	}
	if ( ! $urls ) {
		return null;
	}
	foreach ( array( false, true ) as $force ) {
		$items = sfc_items( $force );
		foreach ( $urls as $u ) {
			$n = sfc_norm( $u );
			if ( isset( $items[ $n ] ) ) {
				return $items[ $n ];
			}
		}
	}
	return null;
}


/**
 * Захист від дублів під час переходу зі старих кампаній на фід:
 * якщо на сайті вже є запис з тим самим посиланням на джерело - новий запис іде в кошик.
 */
function sfc_source_urls( $post_id ) {
	$out = array();
	foreach ( get_post_meta( $post_id ) as $k => $vals ) {
		if ( ! preg_match( '/source|link|url|nap/i', $k ) ) {
			continue;
		}
		foreach ( (array) $vals as $v ) {
			if ( is_string( $v ) && preg_match( '#^https?://#i', $v ) && strlen( $v ) < 500
				&& ! preg_match( '#\.(jpe?g|png|webp|gif|avif)(\?|$)#i', $v )
				&& false === stripos( $v, 'github.io' ) && false === stripos( $v, 'rss.app' ) ) {
				$out[] = $v;
			}
		}
	}
	return array_values( array_unique( $out ) );
}

function sfc_trash_if_dup( $post_id ) {
	global $wpdb;
	$p = get_post( $post_id );
	if ( ! $p || 'trash' === $p->post_status || get_post_meta( $post_id, '_sfc_checked', true ) ) {
		return false;
	}
	$meta = get_post_meta( $post_id );
	if ( ! preg_grep( '/^_?nap/i', array_keys( $meta ) ) ) {
		return false;
	}
	$urls = sfc_source_urls( $post_id );
	if ( ! $urls ) {
		return false;
	}
	$in  = implode( ',', array_fill( 0, count( $urls ), '%s' ) );
	$sql = "SELECT pm.post_id FROM {$wpdb->postmeta} pm JOIN {$wpdb->posts} p ON p.ID = pm.post_id
		WHERE pm.meta_value IN ($in) AND pm.post_id < %d AND p.post_type = 'post'
		AND p.post_status IN ('publish','future','draft','pending','private') LIMIT 1";
	$old = (int) $wpdb->get_var( $wpdb->prepare( $sql, array_merge( $urls, array( $post_id ) ) ) );
	update_post_meta( $post_id, '_sfc_checked', $old ? 'dup:' . $old : 'ok' );
	if ( $old ) {
		wp_trash_post( $post_id );
		return true;
	}
	return false;
}

function sfc_apply( $post_id ) {
	if ( 'post' !== get_post_type( $post_id ) ) {
		return false;
	}
	if ( sfc_trash_if_dup( $post_id ) ) {
		return false;
	}
	$cats = sfc_find_cats( $post_id );
	if ( null === $cats ) {
		return false;
	}
	$map = sfc_map();
	$ids = array();
	foreach ( $cats as $c ) {
		if ( isset( $map[ $c ] ) && ( $id = sfc_term_id( $map[ $c ] ) ) ) {
			$ids[] = $id;
		}
	}
	if ( ! $ids ) {
		return false;
	}
	$ids = array_values( array_unique( $ids ) );
	$cur = wp_get_post_categories( $post_id );
	sort( $ids );
	sort( $cur );
	if ( $cur === $ids ) {
		return false; // вже правильні
	}
	wp_set_post_categories( $post_id, $ids, false );
	update_post_meta( $post_id, '_sfc_done', implode( ',', $cats ) );
	return $ids;
}

// Після збереження запису (мета-поля NAP уже записані).
add_action( 'wp_after_insert_post', function ( $post_id, $post ) {
	if ( 'post' === $post->post_type && 'auto-draft' !== $post->post_status ) {
		sfc_apply( $post_id );
	}
}, 99, 2 );

// Підстраховка: раз на 5 хв перевіряємо записи NAP за останні 3 години
// (на випадок, якщо плагін дописав посилання чи рубрики вже після збереження).
add_filter( 'cron_schedules', function ( $s ) {
	$s['sfc_5min'] = array( 'interval' => 300, 'display' => 'Every 5 minutes' );
	return $s;
} );
add_action( 'init', function () {
	if ( ! wp_next_scheduled( 'sfc_sweep' ) ) {
		wp_schedule_event( time() + 60, 'sfc_5min', 'sfc_sweep' );
	}
} );
add_action( 'sfc_sweep', 'sfc_sweep' );
function sfc_sweep() {
	$ids = get_posts( array(
		'post_type'      => 'post',
		'post_status'    => array( 'publish', 'draft', 'future', 'pending' ),
		'date_query'     => array( array( 'after' => '3 hours ago' ) ),
		'fields'         => 'ids',
		'posts_per_page' => 100,
	) );
	$n = 0;
	foreach ( $ids as $id ) {
		$n += sfc_apply( $id ) ? 1 : 0;
	}
	return $n;
}

// wp eval 'print_r(sfc_test("https://..."));' - перевірка одного посилання
function sfc_test( $link ) {
	$items = sfc_items( true );
	$c     = $items[ sfc_norm( $link ) ] ?? null;
	return array( 'feed_items' => count( $items ), 'categories' => $c );
}
