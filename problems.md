- over time, the same entity might be stored with different names in the db. not sure how to fix this. we could use a canonical entity registry to try to solve this.

- over time, with scale, we might want to add a time weighted component to the score we assign to the cosine distance or the entity graph or the bm25 index. Right now we do have a cutoff tho.

- bitemporal querying. for relationships, we store the time we injested it `t_commit`, and we store the time that the relationship was fonud out, the time of the log itself, `t_valid`. Right now we only filter on `t_commit`, but ideally we should filter by both.

- cross encoding. we dont do the two step process of re-ranking the vectors by cross encoding. instead we just use the scores from hte bi encoder.

- calibrate similarity threshold

- Context Window Is Lookback-Only

- BM25's Inability to Pass the Threshold Gate. bug. Right now we dont consider BM25 correctly in the implementation.