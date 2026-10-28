# Resolve inherited class marks

Collect marks from every class in Python MRO order, starting with the most
specific class. A repeated mark is emitted only at its first occurrence.
Read only marks defined directly in each class and do not mutate mark lists.
