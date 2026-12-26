"""Which files a file search has to read in full: the SQL that finds its candidates and its page first."""

MATCHING_FILE = 'a.id=ANY(ARRAY(SELECT attachment FROM file_candidates))'


def by_date(sort):
    return 'm.sent_at ' + sort + ',m.id ' + sort + ',a.id ' + sort


def caption_search(condition):
    """The CTEs and candidate queries for the files whose message matches `condition`; it is used, with its parameters, twice."""
    # A common word matches tens of thousands of messages without a file. Collect matches only until there is one for
    # every eighth stored file; past that, reading the messages of the files is the smaller side. The planner cannot
    # choose: it does not know the word. The first CTE is read lazily, so the limit also bounds its heap reads.
    ctes = ['caption_matches AS MATERIALIZED (SELECT m.id FROM messages m CROSS JOIN search_query q WHERE NOT m.deleted AND ' + condition + ')',
        "caption_limit AS MATERIALIZED (SELECT greatest(reltuples/8,200)::bigint AS n FROM pg_class WHERE oid='attachments'::regclass)",
        'caption_candidates AS MATERIALIZED (SELECT id FROM caption_matches LIMIT (SELECT n+1 FROM caption_limit))']
    # A join, not message=ANY(ARRAY(...)): an array from a subquery is compared linearly per row (ANYM-579).
    return ctes, ['SELECT ca.id AS attachment FROM attachments ca JOIN caption_candidates cc ON cc.id=ca.message WHERE ca.active',
        'SELECT ca.id FROM attachments ca JOIN messages m ON m.id=ca.message CROSS JOIN search_query q WHERE '
        '(SELECT count(*) FROM caption_candidates)>(SELECT n FROM caption_limit) AND ca.active AND NOT m.deleted AND ' + condition]


def date_page(clauses, sort):
    """The page of a list without filters, picked by date first instead of reading the message of every stored file and sorting.

    `clauses` starts with the condition on the text row, a lateral probe because its six equal columns make the planner
    expect one file in all. Not for a narrowed list: with few matching files the date walk could cross the whole archive."""
    return ('page AS MATERIALIZED (SELECT a.id FROM messages m JOIN attachments a ON a.message=m.id '
        'CROSS JOIN LATERAL (SELECT FROM attachment_text f WHERE f.attachment=a.id AND ' + clauses[0] + ' OFFSET 0) f '
        'WHERE a.active AND NOT m.deleted AND ' + ' AND '.join(clauses[1:]) + ' ORDER BY ' + by_date(sort) + ' LIMIT %s)')


def matched_page(search_join, conditions, sort):
    """The page of a word search in date order: the matching files by date, each checked in full until the page is there.

    The check picks a file's best passage, which reads its text: tens of thousands of pages when a word is in thousands of files."""
    return ('page AS MATERIALIZED (SELECT w.id FROM (SELECT a.id,m.id AS message,m.sent_at FROM attachments a JOIN messages m ON m.id=a.message '
        'WHERE a.active AND ' + MATCHING_FILE + ' ORDER BY ' + by_date(sort) + ' OFFSET 0) w '
        'CROSS JOIN LATERAL (SELECT ' + search_join + ' WHERE a.id=w.id AND ' + ' AND '.join(conditions) + ' OFFSET 0) checked '
        'ORDER BY w.sent_at ' + sort + ',w.message ' + sort + ',w.id ' + sort + ' LIMIT %s)')


def page_first(clauses, args, search_join, passage_args, limit, sort, *, plain, ranked):
    """(CTEs, conditions of the final query, the CTEs' parameters): the page first where date order allows it.

    A ranked search, an exact query and a narrowed list without words keep one query over all their matches."""
    if plain:
        cte, params = date_page(clauses, sort), args
    elif MATCHING_FILE in clauses and not ranked:
        clauses = [clause for clause in clauses if clause != MATCHING_FILE]
        cte, params = matched_page(search_join, clauses, sort), [*passage_args, *args]
    else:
        return [], clauses, []
    return [cte], [*clauses, 'a.id=ANY(ARRAY(SELECT id FROM page))'], [*params, limit + 1]
