from enum import Enum


class Op(Enum):

    # Relational sources
    SOURCE = "SOURCE"
    SOURCE_QUALIFIER = "SOURCE_QUALIFIER"
    VALUES = "VALUES"
    
    #Relational targets
    TARGET = "TARGET"

    # Relational transformations
    FILTER = "FILTER"
    PROJECT = "PROJECT"
    JOIN = "JOIN"
    AGGREGATE = "AGGREGATE"
    DISTINCT = "DISTINCT"
    SORT = "SORT"
    LIMIT = "LIMIT"
    OFFSET = "OFFSET"

    # Set operations
    UNION = "UNION"
    UNION_ALL = "UNION_ALL"
    INTERSECT = "INTERSECT"
    EXCEPT = "EXCEPT"

    # Advanced relational operations
    WINDOW = "WINDOW"