import sys, io, urllib.request, urllib.parse
import pyoxigraph
g = sys.argv[1]
q = 'CONSTRUCT { ?s ?p ?o } WHERE { GRAPH <%s> { ?s ?p ?o } }' % g
data = urllib.parse.urlencode({'query': q}).encode()
req = urllib.request.Request('http://oxigraph-content:7878/query', data=data,
                             headers={'Accept': 'application/n-triples'})
nt = urllib.request.urlopen(req, timeout=180).read()
store = pyoxigraph.Store()
store.bulk_load(io.BytesIO(nt), format=pyoxigraph.RdfFormat.N_TRIPLES)
import ontology_type_fix, equiv_class_fix, property_pun_fix
import reserved_predicate_fix, restriction_property_fix
ontology_type_fix.strip_extra_ontology_types(store)
equiv_class_fix.inject_equivalent_class_declarations(store)
property_pun_fix.drop_mismatched_property_axioms(store)
reserved_predicate_fix.drop_reserved_syntax_predicate_triples(store)
restriction_property_fix.reconcile_restriction_property_kinds(store)
rdfxml = pyoxigraph.serialize(
    (qq.triple for qq in store.quads_for_pattern(None, None, None, None)),
    format=pyoxigraph.RdfFormat.RDF_XML)
sys.stdout.buffer.write(rdfxml)
sys.stderr.write('triples=%d\n' % len(list(store)))
