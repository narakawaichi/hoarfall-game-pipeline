<?php
/**
 * Plugin Name: Game Pipeline Bridge
 * Description: 为本地 game-pipeline-mcp 提供留言/媒体库/发文/可重用区块接口（只读评论 + 受密钥保护）。
 * Version: 1.1.0
 * Author: 依岸归
 * Author URI: https://nav.hoarfall.cn/about
 * Plugin URI: https://nav.hoarfall.cn/
 * Email: narakawaichi@hoarfall.cn
 * License: GPL v2 or later
 * Requires at least: 6.0
 * Requires PHP: 7.4
 * Text Domain: game-pipeline-bridge
 *
 * 安装：放到 wp-content/mu-plugins/game-pipeline-bridge.php，
 * 并在 wp-config.php 里加：
 *   define('GAME_PIPELINE_KEY', '换成一串足够长的随机字符串');
 * 本机环境变量 GAME_PIPELINE_KEY 用同一个值。
 */

if (!defined('ABSPATH')) {
    exit;
}

function gp_bridge_key()
{
    if (defined('GAME_PIPELINE_KEY') && GAME_PIPELINE_KEY) {
        return (string) GAME_PIPELINE_KEY;
    }
    return (string) get_option('game_pipeline_key', '');
}

function gp_bridge_auth($request)
{
    $key = gp_bridge_key();
    $sent = (string) $request->get_header('x-pipeline-key');
    if ($key === '' || $sent === '') {
        return new WP_Error('gp_forbidden', '缺少 X-Pipeline-Key', array('status' => 401));
    }
    if (!hash_equals($key, $sent)) {
        return new WP_Error('gp_forbidden', 'X-Pipeline-Key 不正确', array('status' => 403));
    }
    return true;
}

function gp_bridge_ok($data)
{
    return array('ok' => true, 'data' => $data);
}

function gp_bridge_register()
{
    $ns = 'game-pipeline/v1';
    register_rest_route($ns, '/health', array(
        'methods' => 'GET',
        'callback' => 'gp_bridge_health',
        'permission_callback' => 'gp_bridge_auth',
    ));
    register_rest_route($ns, '/comments', array(
        'methods' => 'GET',
        'callback' => 'gp_bridge_comments',
        'permission_callback' => 'gp_bridge_auth',
    ));
    register_rest_route($ns, '/media-sideload', array(
        'methods' => 'POST',
        'callback' => 'gp_bridge_media',
        'permission_callback' => 'gp_bridge_auth',
    ));
    register_rest_route($ns, '/create-post', array(
        'methods' => 'POST',
        'callback' => 'gp_bridge_create_post',
        'permission_callback' => 'gp_bridge_auth',
    ));
    register_rest_route($ns, '/mark-ai', array(
        'methods' => 'POST',
        'callback' => 'gp_bridge_mark_ai',
        'permission_callback' => 'gp_bridge_auth',
    ));
    register_rest_route($ns, '/block', array(
        'methods' => 'GET',
        'callback' => 'gp_bridge_block',
        'permission_callback' => 'gp_bridge_auth',
    ));
}
add_action('rest_api_init', 'gp_bridge_register');

function gp_bridge_register_meta()
{
    foreach (array('gp_ai_generated', 'gp_ai_tool', 'gp_ai_at') as $key) {
        register_post_meta('post', $key, array(
            'type' => 'string',
            'single' => true,
            'show_in_rest' => true,
            'sanitize_callback' => 'sanitize_text_field',
        ));
    }
}
add_action('init', 'gp_bridge_register_meta');

function gp_bridge_ai_head_meta()
{
    if (!is_singular('post')) {
        return;
    }
    $post_id = get_queried_object_id();
    if (!$post_id || get_post_meta($post_id, 'gp_ai_generated', true) !== '1') {
        return;
    }
    echo '<meta name="ai-generated" content="true" />' . "\n";
    echo '<meta name="generator" content="game-pipeline-mcp" />' . "\n";
}
add_action('wp_head', 'gp_bridge_ai_head_meta', 1);

/**
 * 在文章标题最前面加一个「AI整理」小标签（列表页和文章页都会显示）。
 * 用子比子主题已有的 .xiazhi_qz_prefix 样式，不改主题文件。
 */
function gp_bridge_ai_title_prefix($title, $post_id = 0)
{
    if (is_admin() || is_feed()) {
        return $title;
    }
    if (defined('REST_REQUEST') && REST_REQUEST) {
        return $title;
    }
    if (!$post_id || get_post_type($post_id) !== 'post') {
        return $title;
    }
    if (get_post_meta($post_id, 'gp_ai_generated', true) !== '1') {
        return $title;
    }
    if (strpos($title, 'gp-ai-title-prefix') !== false) {
        return $title;
    }
    return '<span class="xiazhi_qz_prefix gp-ai-title-prefix" style="background:#1971c2;color:#fff;">AI整理</span> ' . $title;
}
add_filter('the_title', 'gp_bridge_ai_title_prefix', 20, 2);

function gp_bridge_health($request = null)
{
    $user = wp_get_current_user();
    return gp_bridge_ok(array(
        'version' => '1.1.0',
        'wp' => get_bloginfo('version'),
        'site' => get_bloginfo('name'),
        'user' => $user ? $user->user_login : '',
    ));
}

function gp_bridge_comments($request)
{
    $post = absint($request->get_param('post'));
    $limit = absint($request->get_param('limit'));
    if ($limit < 1) {
        $limit = 200;
    }
    $limit = min($limit, 1000);
    $since = sanitize_text_field((string) $request->get_param('since'));
    $include_marked = rest_sanitize_boolean($request->get_param('include_marked'));
    $mark_key = sanitize_key((string) $request->get_param('mark_key'));
    if ($mark_key === '') {
        $mark_key = 'zibll_child_comment_mark';
    }

    $args = array(
        'status' => 'approve',
        'number' => $limit,
        'orderby' => 'comment_date_gmt',
        'order' => 'DESC',
        'no_found_rows' => true,
    );
    if ($post > 0) {
        $args['post_id'] = $post;
    }
    if ($since !== '') {
        $args['date_query'] = array(
            array('column' => 'comment_date_gmt', 'after' => $since, 'inclusive' => true),
        );
    }

    $comments = get_comments($args);
    $out = array();
    foreach ($comments as $comment) {
        $marked = (bool) get_comment_meta($comment->comment_ID, $mark_key, true);
        if ($marked && !$include_marked) {
            continue;
        }
        $out[] = array(
            'id' => (int) $comment->comment_ID,
            'post' => (int) $comment->comment_post_ID,
            'post_title' => get_the_title($comment->comment_post_ID),
            'author' => $comment->comment_author,
            'date' => $comment->comment_date_gmt,
            'content' => $comment->comment_content,
            'marked' => $marked,
            'link' => get_comment_link($comment),
        );
    }
    return gp_bridge_ok(array('comments' => $out, 'count' => count($out)));
}

function gp_bridge_media($request)
{
    require_once ABSPATH . 'wp-admin/includes/file.php';
    require_once ABSPATH . 'wp-admin/includes/media.php';
    require_once ABSPATH . 'wp-admin/includes/image.php';

    $post_id = absint($request->get_param('post_id'));
    $name = sanitize_file_name((string) $request->get_param('filename'));
    if ($name === '') {
        $name = 'image.jpg';
    }
    $url = esc_url_raw((string) $request->get_param('url'));
    $b64 = (string) $request->get_param('file_base64');
    $tmp = false;

    if ($url !== '') {
        $tmp = download_url($url, 120);
        if (is_wp_error($tmp)) {
            return new WP_Error('gp_download', $tmp->get_error_message(), array('status' => 400));
        }
    } elseif ($b64 !== '') {
        $raw = base64_decode($b64, true);
        if ($raw === false) {
            return new WP_Error('gp_base64', 'file_base64 解码失败', array('status' => 400));
        }
        $tmp = wp_tempnam($name);
        if (!$tmp) {
            return new WP_Error('gp_temp', '创建临时文件失败', array('status' => 500));
        }
        if (file_put_contents($tmp, $raw) === false) {
            @unlink($tmp);
            return new WP_Error('gp_write', '写临时文件失败', array('status' => 500));
        }
    } else {
        return new WP_Error('gp_input', '需要 url 或 file_base64', array('status' => 400));
    }

    $file = array(
        'name' => $name,
        'tmp_name' => $tmp,
        'error' => 0,
        'size' => filesize($tmp),
        'type' => '',
    );
    $attachment_id = media_handle_sideload($file, $post_id);
    if (is_wp_error($attachment_id)) {
        @unlink($tmp);
        return new WP_Error('gp_sideload', $attachment_id->get_error_message(), array('status' => 500));
    }
    return gp_bridge_ok(array(
        'id' => (int) $attachment_id,
        'url' => wp_get_attachment_url($attachment_id),
        'mime' => get_post_mime_type($attachment_id),
    ));
}

function gp_bridge_create_post($request)
{
    $payload = $request->get_json_params();
    if (!is_array($payload)) {
        return new WP_Error('gp_json', '请求体必须是 JSON', array('status' => 400));
    }
    $title = wp_strip_all_tags((string) ($payload['title'] ?? ''));
    if ($title === '') {
        return new WP_Error('gp_title', '缺少 title', array('status' => 400));
    }
    $status = (string) ($payload['status'] ?? 'draft');
    if (!in_array($status, array('draft', 'publish', 'pending', 'private'), true)) {
        $status = 'draft';
    }
    $author = absint($payload['author'] ?? 1);
    if ($author < 1) {
        $author = 1;
    }

    $postarr = array(
        'post_title' => $title,
        'post_content' => wp_slash(user_can($author, 'unfiltered_html')
            ? (string) ($payload['content'] ?? '')
            : wp_kses_post((string) ($payload['content'] ?? ''))),
        'post_status' => $status,
        'post_author' => $author,
        'post_type' => 'post',
    );
    // 以作者身份插入，避免当前用户为 0 时 kses 把 Gutenberg 区块注释/内联样式过滤掉。
    wp_set_current_user($author);
    $post_id = wp_insert_post($postarr, true);
    if (is_wp_error($post_id)) {
        return new WP_Error('gp_insert', $post_id->get_error_message(), array('status' => 500));
    }

    $categories = array();
    foreach ((array) ($payload['categories'] ?? array()) as $cat) {
        $cat = absint($cat);
        if ($cat > 0) {
            $categories[] = $cat;
        }
    }
    if ($categories) {
        wp_set_post_categories($post_id, $categories);
    }
    $topics = array();
    foreach ((array) ($payload['topics'] ?? array()) as $topic) {
        $topic = absint($topic);
        if ($topic > 0) {
            $topics[] = $topic;
        }
    }
    if ($topics) {
        wp_set_object_terms($post_id, $topics, 'topics');
    }
    $tags = $payload['tags'] ?? array();
    if (is_array($tags) && $tags) {
        wp_set_post_tags($post_id, $tags, false);
    }

    $meta = $payload['meta'] ?? array();
    if (is_array($meta)) {
        foreach ($meta as $key => $value) {
            $key = sanitize_key((string) $key);
            // 以 _ 开头的是 WordPress 内部 meta（_thumbnail_id / _edit_lock 等），一律不覆盖。
            if ($key === '' || $key[0] === '_') {
                continue;
            }
            update_post_meta($post_id, $key, is_scalar($value) ? (string) $value : wp_json_encode($value));
        }
    }

    $featured = absint($payload['featured_media'] ?? 0);
    if ($featured > 0) {
        set_post_thumbnail($post_id, $featured);
    }

    return gp_bridge_ok(array(
        'id' => (int) $post_id,
        'link' => get_permalink($post_id),
        'status' => get_post_status($post_id),
        'title' => get_the_title($post_id),
    ));
}

function gp_bridge_ai_badge_html($text)
{
    if ($text === '') {
        $text = 'AI 自动化整理发布';
    }
    return '<!-- wp:paragraph {"className":"gp-ai-badge"} -->' . "\n"
        . '<p class="gp-ai-badge" style="display:inline-block;margin:0 0 16px;padding:3px 10px;'
        . 'border-radius:999px;background:#f1f3f5;color:#666;font-size:12px;'
        . 'border:1px solid #e2e5e8;">' . esc_html($text) . '</p>' . "\n"
        . '<!-- /wp:paragraph -->';
}

function gp_bridge_ai_note_html($note)
{
    if ($note === '') {
        $note = '本文由 AI 自动化流程整理并上传。';
    }
    return '<!-- wp:paragraph {"className":"gp-ai-note"} -->' . "\n"
        . '<p class="gp-ai-note" style="color:#8a8a8a;font-size:13px;line-height:1.7;'
        . 'border-top:1px dashed #ddd;padding-top:10px;margin-top:24px;">'
        . '<strong>AI 声明：</strong>' . esc_html($note) . '</p>' . "\n"
        . '<!-- /wp:paragraph -->';
}

function gp_bridge_strip_ai_blocks($content)
{
    $patterns = array(
        '/<!--\s*wp:paragraph[^>]*?-->\s*<p[^>]*class="[^"]*gp-ai-(?:badge|note)[^"]*"[^>]*>[\s\S]*?<\/p>\s*<!--\s*\/wp:paragraph\s*-->/i',
        '/<p[^>]*class="[^"]*gp-ai-(?:badge|note)[^"]*"[^>]*>[\s\S]*?<\/p>/i',
    );
    $content = preg_replace($patterns, '', (string) $content);
    return trim((string) $content);
}

function gp_bridge_mark_ai($request)
{
    $payload = $request->get_json_params();
    if (!is_array($payload)) {
        return new WP_Error('gp_json', '请求体必须是 JSON', array('status' => 400));
    }
    $ids = array();
    foreach ((array) ($payload['post_ids'] ?? array()) as $id) {
        $id = absint($id);
        if ($id > 0 && !in_array($id, $ids, true)) {
            $ids[] = $id;
        }
    }
    if (!$ids) {
        return new WP_Error('gp_ids', '缺少 post_ids', array('status' => 400));
    }
    if (count($ids) > 200) {
        return new WP_Error('gp_ids_limit', '一次最多 200 篇', array('status' => 400));
    }
    $note = (string) ($payload['note'] ?? '');
    $tag = sanitize_text_field((string) ($payload['tag'] ?? 'AI生成'));
    $badge = sanitize_text_field((string) ($payload['badge'] ?? 'AI 自动化整理发布'));
    $dry_run = rest_sanitize_boolean($payload['dry_run'] ?? false);
    $results = array();

    foreach ($ids as $id) {
        $post = get_post($id);
        if (!$post || $post->post_type !== 'post') {
            $results[] = array('id' => $id, 'status' => 'not_found');
            continue;
        }
        $content = (string) $post->post_content;
        $has_badge = strpos($content, 'gp-ai-badge') !== false;
        $has_note = strpos($content, 'gp-ai-note') !== false;
        $has_meta = get_post_meta($id, 'gp_ai_generated', true) === '1';
        $has_tag = $tag === '' ? true : has_tag($tag, $id);
        $front = gp_bridge_ai_badge_html($badge) . "\n\n" . gp_bridge_ai_note_html($note);
        $clean = gp_bridge_strip_ai_blocks($content);
        $new_content = $front . ($clean === '' ? '' : "\n\n" . $clean);
        $is_front = $has_badge && $has_note && strpos($content, $front) === 0;
        if ($is_front && $has_meta && $has_tag) {
            $results[] = array('id' => $id, 'status' => 'already_marked');
            continue;
        }
        if ($dry_run) {
            $results[] = array(
                'id' => $id,
                'status' => 'would_mark',
                'move_to_front' => !$is_front,
                'add_badge' => !$has_badge,
                'add_note' => !$has_note,
                'add_meta' => !$has_meta,
                'add_tag' => !$has_tag,
            );
            continue;
        }

        wp_set_current_user((int) $post->post_author > 0 ? (int) $post->post_author : 1);
        if ($new_content !== $content) {
            $updated = wp_update_post(array(
                'ID' => $id,
                'post_content' => wp_slash($new_content),
            ), true);
            if (is_wp_error($updated)) {
                $results[] = array('id' => $id, 'status' => 'update_failed', 'error' => $updated->get_error_message());
                continue;
            }
        }
        update_post_meta($id, 'gp_ai_generated', '1');
        update_post_meta($id, 'gp_ai_tool', 'game-pipeline-mcp/1.1.0');
        update_post_meta($id, 'gp_ai_at', current_time('c'));
        if ($tag !== '') {
            wp_set_post_tags($id, array($tag), true);
        }
        clean_post_cache($id);
        $results[] = array(
            'id' => $id,
            'status' => 'marked',
            'move_to_front' => !$is_front,
            'add_badge' => !$has_badge,
            'add_note' => !$has_note,
            'add_meta' => !$has_meta,
            'add_tag' => !$has_tag,
        );
    }

    return gp_bridge_ok(array(
        'dry_run' => $dry_run,
        'count' => count($results),
        'results' => $results,
    ));
}

function gp_bridge_block($request)
{
    $block_id = absint($request->get_param('id'));
    if ($block_id < 1) {
        return new WP_Error('gp_id', '缺少 id', array('status' => 400));
    }
    $post = get_post($block_id);
    if (!$post || $post->post_type !== 'wp_block') {
        return new WP_Error('gp_block', '可重用区块不存在', array('status' => 404));
    }
    return gp_bridge_ok(array(
        'id' => (int) $block_id,
        'title' => $post->post_title,
        'content' => $post->post_content,
    ));
}
