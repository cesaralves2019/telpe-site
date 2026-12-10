from pyspark.sql import SparkSession
spark = SparkSession.builder.getOrCreate()
region = "eu"
base = spark.sql(f"""
    SELECT order_id, customer_id, amount FROM sales.orders WHERE region = '{region}'
""")
base.createOrReplaceTempView("orders_region")
top = spark.sql("SELECT customer_id, SUM(amount) AS total FROM orders_region GROUP BY customer_id")
top.write.mode("overwrite").saveAsTable("gold.customer_totals")
