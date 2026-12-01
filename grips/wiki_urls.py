from django.urls import path, re_path
from grips import wiki_views

app_name = "wiki"

urlpatterns = [
    path("", wiki_views.wiki_index, name="index"),
    path("activity/", wiki_views.wiki_activity, name="activity"),
    path("graph/", wiki_views.wiki_graph, name="graph"),
    path("research/reading/", wiki_views.wiki_reading_list, name="reading_list"),
    path("research/matrix/", wiki_views.wiki_synthesis_matrix, name="synthesis_matrix"),
    path("api/graph-data/", wiki_views.wiki_graph_data, name="graph_data"),
    path("api/query-links/", wiki_views.wiki_query_links, name="query_links"),
    path("api/live-search/", wiki_views.wiki_live_search, name="live_search"),
    path("api/tree-children/<int:concept_id>/", wiki_views.wiki_tree_children, name="tree_children"),
    path("api/source-passage/<slug:slug>/", wiki_views.wiki_source_passage, name="source_passage"),
    path("api/grounding/<slug:slug>/", wiki_views.wiki_grounding_action, name="grounding_action"),
    path("api/elaborate/<slug:slug>/", wiki_views.wiki_elaborate_concept, name="elaborate_concept"),
    re_path(r"^api/save/(?P<path>.*)$", wiki_views.wiki_save, name="save"),
    re_path(r"^history/(?P<path>.*)$", wiki_views.wiki_history, name="history"),
    re_path(r"^(?P<path>.*)/$", wiki_views.wiki_page, name="page"),
    re_path(r"^(?P<path>.*)$", wiki_views.wiki_page, name="page_raw"),
]
