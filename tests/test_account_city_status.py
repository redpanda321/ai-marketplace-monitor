from ai_marketplace_monitor.facebook_session import FacebookSessionStore


def test_account_city_is_read_back_without_claiming_a_session(tmp_path):
    store = FacebookSessionStore(tmp_path)
    status = store.status('[marketplace.facebook]\nsearch_city="calgary"\n')
    assert status['search_city'] == 'calgary'
    assert status['session_valid'] is False
    assert not store.state_path.exists()


def test_missing_city_does_not_invent_vancouver(tmp_path):
    assert FacebookSessionStore(tmp_path).status('')['search_city'] is None
